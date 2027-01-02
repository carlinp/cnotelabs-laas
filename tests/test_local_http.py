"""The development-only HTTP adapter: what it forwards, and what it refuses."""

import json
import socket
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest

import local_http
import location_resolver
from resolver import LocationResolver
from support import TABLE_SCHEMA, InMemoryLocationRepository

PAYLOADS = Path(__file__).resolve().parents[1] / "examples" / "payloads"
V1, V2 = "/v1/locations/resolve", "/v2/locations/resolve"


@pytest.fixture
def port():
    with local_http.LocalServer(("127.0.0.1", 0), local_http.LambdaAdapter) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_port
        server.shutdown()


@pytest.fixture
def repository(monkeypatch):
    store = InMemoryLocationRepository()
    monkeypatch.setattr(
        location_resolver, "get_resolver", lambda: LocationResolver(store)
    )
    return store


@pytest.fixture
def no_handler(monkeypatch):
    def fail(event, context):
        raise AssertionError("the handler was called")

    monkeypatch.setattr(local_http, "lambda_handler", fail)


def send(port, path, body=b"", method="POST"):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request(method, path, body)
    response = connection.getresponse()
    answer = json.loads(response.read())
    connection.close()
    return response, answer


def send_raw(port, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(request)
        client.shutdown(socket.SHUT_WR)
        return b"".join(iter(lambda: client.recv(4096), b""))


def test_example_payloads_get_one_id_from_both_routes(port, repository):
    first, one = send(port, V1, (PAYLOADS / "resolve-v1.json").read_bytes())
    second, two = send(port, V2, (PAYLOADS / "resolve-v2.json").read_bytes())
    assert (first.status, second.status) == (201, 200)
    assert one["location_id"] == two["location_id"]
    assert len(repository.by_digest) == 1
    assert "submission" not in one
    assert two["submission"]["source_context"] == "partner-A"
    assert two["submission_stored"] is False
    assert first.getheader("content-type") == "application/json"


def test_handler_errors_pass_through(port, repository):
    malformed, one = send(port, V1, b"{not json")
    payload = json.loads((PAYLOADS / "resolve-v2.json").read_bytes())
    payload["address"]["country_code"] = "CA"
    unsupported, two = send(port, V2, json.dumps(payload).encode())
    assert (malformed.status, one["error"]["code"]) == (400, "MALFORMED_REQUEST")
    assert (unsupported.status, two["error"]["code"]) == (422, "UNSUPPORTED_ADDRESS")
    assert repository.calls == []


@pytest.mark.parametrize("extra", [1, 2_000_000])
def test_the_handler_enforces_its_own_body_limit(port, repository, extra):
    # Two-byte characters, so that the cut can fall inside one.
    limit = location_resolver.MAX_BODY_BYTES
    body = ("\u00e9" * (limit + extra)).encode()[: limit + extra]
    response, answer = send(port, V1, body)
    assert response.status == 400
    assert answer["error"]["message"] == f"body must be at most {limit} bytes"


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/"), ("POST", "/v3/locations/resolve"), ("POST", V1 + "/"), ("GET", V1)],
)
def test_unknown_routes_never_reach_the_handler(port, no_handler, method, path):
    response, answer = send(port, path, b"{}", method)
    assert (response.status, answer) == (404, {"message": "Not Found"})


@pytest.mark.parametrize(
    "headers",
    [
        b"",
        b"Content-Length: -1\r\n",
        b"Content-Length: ten\r\n",
        b"Content-Length: " + b"9" * 5000 + b"\r\n",
        b"Content-Length: 50\r\n",  # more than is sent
        b"Transfer-Encoding: chunked\r\n",
    ],
)
def test_bad_lengths_never_reach_the_handler(port, no_handler, headers):
    request = b"POST " + V1.encode() + b" HTTP/1.1\r\nHost: x\r\n" + headers + b"\r\n{}"
    assert send_raw(port, request).startswith(b"HTTP/1.1 400 ")


def test_a_port_in_use_is_reported(port):
    with pytest.raises(OSError):
        local_http.LocalServer(("127.0.0.1", port), local_http.LambdaAdapter)


@pytest.mark.parametrize(
    "setting",
    [
        {"AWS_ENDPOINT_URL_DYNAMODB": "https://dynamodb.us-east-1.amazonaws.com"},
        {"TABLE_NAME": "Production"},
        {"GSI1_NAME": "Other"},
    ],
)
def test_other_targets_are_refused(setting):
    with pytest.raises(SystemExit):
        local_http.use_local_settings(dict(setting))


def test_settings_from_the_terminal_cannot_lead_to_aws():
    environ = {
        "AWS_PROFILE": "real",
        "AWS_SESSION_TOKEN": "real",
        "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true",
        "HTTPS_PROXY": "http://proxy",
        "PATH": "kept",
    }
    local_http.use_local_settings(environ)
    assert environ["AWS_ENDPOINT_URL_DYNAMODB"] == "http://127.0.0.1:8000"
    assert environ["AWS_ACCESS_KEY_ID"] == "localdummy"
    assert environ["PATH"] == "kept"
    assert not environ.keys() & {
        "AWS_PROFILE",
        "AWS_SESSION_TOKEN",
        "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS",
        "HTTPS_PROXY",
    }


def test_audit_hook_allows_only_loopback():
    local_http.loopback_only("socket.connect", (None, ("127.0.0.1", 8000)))
    with pytest.raises(RuntimeError):
        local_http.loopback_only("socket.connect", (None, ("192.0.2.1", 443)))
    with pytest.raises(RuntimeError):
        local_http.loopback_only("socket.getaddrinfo", ("example.com", 443))


@pytest.fixture
def practice_client(emulated_client):
    yield emulated_client
    emulated_client.delete_table(TableName=local_http.TABLE_NAME)


def test_table_is_created_once_and_its_items_are_kept(practice_client):
    assert local_http.prepare_table(practice_client) == "created, empty"
    item = {"PK": {"S": "a"}, "SK": {"S": "b"}}
    practice_client.put_item(TableName=local_http.TABLE_NAME, Item=item)
    assert local_http.prepare_table(practice_client) == "found"
    assert practice_client.scan(TableName=local_http.TABLE_NAME)["Items"] == [item]


def test_table_with_another_schema_is_refused(practice_client):
    [index] = TABLE_SCHEMA["GlobalSecondaryIndexes"]
    keys_only = index | {"Projection": {"ProjectionType": "KEYS_ONLY"}}
    practice_client.create_table(
        TableName=local_http.TABLE_NAME,
        **TABLE_SCHEMA | {"GlobalSecondaryIndexes": [keys_only]},
    )
    with pytest.raises(SystemExit, match="different schema"):
        local_http.prepare_table(practice_client)
