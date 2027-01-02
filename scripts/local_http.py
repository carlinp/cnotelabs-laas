"""Development only: send real HTTP requests to the Lambda handler on this PC.

    .\\.venv\\Scripts\\python scripts\\local_http.py        (Ctrl+C stops it)

    curl.exe or Postman --> this script --> lambda_handler --> DynamoDB Local
                            127.0.0.1:8080                     127.0.0.1:8000

It does the part of API Gateway's job that the handler needs: it turns an HTTP
request into an event, and the handler's answer into an HTTP response. It knows
nothing about addresses. It does not imitate IAM or SigV4, throttling, or the
Lambda runtime, and it must never be reachable from another computer.

It can only use the practice table on DynamoDB Local. It creates that table if
it is missing, and never deletes anything.
"""

import base64
import json
import logging
import os
import socket
import sys
import uuid
from collections.abc import MutableMapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402
from botocore.exceptions import BotoCoreError  # noqa: E402

from location_resolver import MAX_BODY_BYTES, V2_ROUTE_KEY, lambda_handler  # noqa: E402
from support import INDEX_NAME, TABLE_SCHEMA  # noqa: E402  (the schema only)

HOST, PORT = "127.0.0.1", 8080
DYNAMODB_ENDPOINT = "http://127.0.0.1:8000"
TABLE_NAME = "LaaSPractice"

ROUTE_KEYS = {"POST /v1/locations/resolve", V2_ROUTE_KEY}

# The function's timeout in app.py. It does not count down here, so that a
# pause at a breakpoint does not use up the time.
REMAINING_MILLISECONDS = 10_000
MAX_DISCARDED_BYTES = 1024 * 1024


class LambdaAdapter(BaseHTTPRequestHandler):
    """One HTTP request in, one Lambda invocation, one HTTP response out."""

    protocol_version = "HTTP/1.1"  # so that curl's "Expect: 100-continue" works
    timeout = 5  # seconds to wait for a client that stops sending

    def _serve(self) -> None:
        route_key = f"{self.command} {self.path.split('?')[0]}"
        try:
            length = self._content_length()
        except ValueError as error:
            self._reply(400, {"message": str(error)})
            return
        # One byte over the limit is enough for the handler to refuse the body,
        # so its own rule applies and a huge body never fills the memory.
        body = self.rfile.read(min(length, MAX_BODY_BYTES + 1))
        # Windows can lose the reply if the connection closes with data unread.
        self.rfile.read(min(length - len(body), MAX_DISCARDED_BYTES))

        if route_key not in ROUTE_KEYS:
            # An HTTP API gives this answer for a wrong path or a wrong method.
            self._reply(404, {"message": "Not Found"})
        elif len(body) < min(length, MAX_BODY_BYTES + 1):
            self._reply(400, {"message": "the body is shorter than Content-Length"})
        else:
            response = lambda_handler(
                to_event(route_key, body, request_id=str(uuid.uuid4())),
                SimpleNamespace(
                    aws_request_id=str(uuid.uuid4()),
                    get_remaining_time_in_millis=lambda: REMAINING_MILLISECONDS,
                ),
            )
            self._send(response["statusCode"], response["headers"], response["body"])

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _serve

    def _content_length(self) -> int:
        if "Transfer-Encoding" in self.headers:
            raise ValueError("Transfer-Encoding is not supported; send Content-Length")
        value = self.headers.get("Content-Length")
        if value is None:
            if self.command == "POST":
                raise ValueError("Content-Length is required")
            return 0
        if not (value.isascii() and value.isdigit() and len(value) < 16):
            raise ValueError("Content-Length is not valid")
        return int(value)

    def _reply(self, status: int, body: dict[str, Any]) -> None:
        """An answer from this adapter. The handler was not called."""
        self._send(status, {"content-type": "application/json"}, json.dumps(body))

    def _send(self, status: int, headers: dict[str, str], body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("content-length", str(len(payload)))
        self.send_header("connection", "close")  # this also ends the connection
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)


def to_event(route_key: str, body: bytes, *, request_id: str) -> dict[str, Any]:
    """The parts of an API Gateway event (format 2.0) that the handler reads."""
    try:
        text, is_base64 = body.decode("utf-8"), False
    except UnicodeDecodeError:
        text, is_base64 = base64.b64encode(body).decode("ascii"), True
    return {
        "version": "2.0",
        "routeKey": route_key,
        "requestContext": {"requestId": request_id},
        "body": text,
        "isBase64Encoded": is_base64,
    }


class LocalServer(HTTPServer):
    # Python's default would let two servers share a port on Windows.
    allow_reuse_address = False

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def use_local_settings(environ: MutableMapping[str, str]) -> None:
    """Point this process, and only this process, at DynamoDB Local.

    A setting that names another endpoint or table stops the program: someone
    meant something else, and guessing could write to the wrong place.
    """
    settings = {
        "AWS_ENDPOINT_URL_DYNAMODB": DYNAMODB_ENDPOINT,
        "TABLE_NAME": TABLE_NAME,
        "GSI1_NAME": INDEX_NAME,
    }
    for name, expected in settings.items():
        if environ.get(name, expected).rstrip("/") != expected:
            raise SystemExit(f"{name} is set, but not to {expected}. Nothing started.")
    for name in list(environ):
        if name.upper().startswith("AWS_") or name.upper().endswith("_PROXY"):
            del environ[name]
    environ.update(
        settings,
        AWS_ACCESS_KEY_ID="localdummy",
        AWS_SECRET_ACCESS_KEY="localdummy",
        AWS_DEFAULT_REGION="us-east-1",
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        AWS_EC2_METADATA_DISABLED="true",
        NO_PROXY="*",
    )


def loopback_only(event: str, args: tuple[Any, ...]) -> None:
    """An audit hook, as a second safeguard: no connection leaves this PC."""
    if event == "socket.connect" and args[1][0] != HOST:
        raise RuntimeError("blocked a connection to another computer")
    if event == "socket.getaddrinfo" and args[0] not in (HOST, HOST.encode()):
        raise RuntimeError("blocked a name lookup")


def prepare_table(client: Any) -> str:
    """Create the practice table if it is missing. Never change one that exists."""
    try:
        client.describe_table(TableName=TABLE_NAME)
        outcome = "found"
    except client.exceptions.ResourceNotFoundException:
        client.create_table(TableName=TABLE_NAME, **TABLE_SCHEMA)
        outcome = "created, empty"
    client.get_waiter("table_exists").wait(TableName=TABLE_NAME)  # until ACTIVE
    table = client.describe_table(TableName=TABLE_NAME)["Table"]
    if _shape(table) != _shape(TABLE_SCHEMA):
        raise SystemExit(f"{TABLE_NAME} has a different schema. Nothing was changed.")
    return outcome


def _shape(table: dict[str, Any]) -> Any:
    """Keys, indexes and projections, without what DynamoDB adds or reorders."""
    return (
        table["KeySchema"],
        {
            item["AttributeName"]: item["AttributeType"]
            for item in table["AttributeDefinitions"]
        },
        {
            index["IndexName"]: (
                index["KeySchema"],
                index["Projection"]["ProjectionType"],
                set(index["Projection"].get("NonKeyAttributes", [])),
            )
            for index in table.get("GlobalSecondaryIndexes", [])
        },
    )


def main() -> None:
    use_local_settings(os.environ)
    sys.addaudithook(loopback_only)  # cannot be removed once added
    logging.basicConfig(format="log: %(message)s", stream=sys.stdout)

    client = boto3.client(
        "dynamodb",
        config=Config(
            connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 1}
        ),
    )
    # The handler builds its client from the same settings, so this covers both.
    if client.meta.endpoint_url != DYNAMODB_ENDPOINT:
        raise SystemExit("the SDK ignored the local endpoint. Nothing started.")
    try:
        outcome = prepare_table(client)
    except BotoCoreError as error:
        raise SystemExit(
            f"DynamoDB Local does not answer at {DYNAMODB_ENDPOINT} ({type(error).__name__}).\n"
            r"Start it in another window: C:\aws_tools\dynamodb-local\start-local.ps1"
        ) from None
    print(f"table {TABLE_NAME} at {DYNAMODB_ENDPOINT}: {outcome}")

    try:
        server = LocalServer((HOST, PORT), LambdaAdapter)
    except OSError as error:
        raise SystemExit(f"cannot listen on {HOST}:{PORT}: {error}") from None
    with server:
        for route_key in sorted(ROUTE_KEYS):
            method, path = route_key.split()
            print(f"ready: {method} http://{HOST}:{PORT}{path}")
        print("Ctrl+C stops it", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("stopped")


if __name__ == "__main__":
    main()
