"""HTTP boundary tests: real handler, real normalizer, moto table."""

import base64
import json
import logging
from types import SimpleNamespace

import pytest

import location_resolver
from errors import IntegrityError
from repository import DynamoLocationRepository
from resolver import LocationResolver
from support import (
    INDEX_NAME,
    LOOKALIKE_SPELLINGS,
    TABLE_NAME,
    canceled,
    client_error,
    lookalike_address,
    submitted,
)

ADDRESS = {
    "address1": "123 Example Street",
    "address2": "Apt 4B",
    "city": "Example City",
    "state": "FL",
    "postal_code": "32601",
    "country": "US",
}


def event(body, **extra):
    if not isinstance(body, str):
        body = json.dumps(body)
    return {
        "version": "2.0",
        "routeKey": "POST /v1/locations/resolve",
        "requestContext": {"requestId": "api-request-1"},
        "body": body,
        "isBase64Encoded": False,
    } | extra


@pytest.fixture
def call(spy):
    """Send an event through the handler; return (status, body, headers)."""
    resolver = LocationResolver(
        DynamoLocationRepository(
            spy, table_name=TABLE_NAME, index_name=INDEX_NAME, sleep=lambda _: None
        )
    )

    def send(request, provider=lambda: resolver):
        response = location_resolver.handle(
            request,
            resolver_provider=provider,
            time_left=lambda: 10.0,
            request_id="lambda-request-1",
        )
        return response["statusCode"], json.loads(response["body"]), response["headers"]

    return send


def with_address(**changes):
    return {"address": ADDRESS | changes}


# -- success ----------------------------------------------------------------


def test_mint_then_exact_hit(call):
    status, minted, headers = call(event({"address": ADDRESS}))
    assert status == 201
    assert headers["content-type"] == "application/json"
    assert set(minted) == {
        "status", "location_id", "standardized_address",
        "identity_version", "normalization_version",
    }  # fmt: skip
    assert minted["status"] == "MINTED_NEW"
    assert minted["standardized_address"] == {
        "street": "123 EXAMPLE ST",
        "unit": "APT 4B",
        "city": "EXAMPLE CITY",
        "state": "FL",
        "postal_code": "32601",
        "country": "US",
    }

    status, found, _ = call(event(with_address(address1="123 EXAMPLE ST")))
    assert (status, found["status"]) == (200, "EXISTING_EXACT")
    assert found["location_id"] == minted["location_id"]


def test_candidates_are_labeled_as_advisory(call):
    _, neighbor, _ = call(event(with_address(address2="Apt 4C")))
    status, body, _ = call(event({"address": ADDRESS, "include_candidates": True}))
    assert status == 201
    discovery = body["candidate_discovery"]
    assert (discovery["status"], discovery["advisory"]) == ("COMPLETE", True)
    [candidate] = discovery["candidates"]
    assert candidate["location_id"] == neighbor["location_id"] != body["location_id"]
    assert candidate["differences"] == ["UNIT"]


def test_race_winner_is_not_also_listed_as_a_candidate(call, spy, dynamodb):
    rival = LocationResolver(
        DynamoLocationRepository(dynamodb, table_name=TABLE_NAME, index_name=INDEX_NAME)
    )
    # The rival commits after our exact lookup but before our index query.
    spy.before["query"] = [lambda: rival.resolve(submitted())]
    status, body, _ = call(event({"address": ADDRESS, "include_candidates": True}))
    assert (status, body["status"]) == (200, "EXISTING_EXACT")
    assert body["candidate_discovery"]["candidates"] == []


def test_base64_body(call):
    encoded = base64.b64encode(json.dumps({"address": ADDRESS}).encode()).decode()
    assert call(event(encoded, isBase64Encoded=True))[0] == 201


# -- rejection --------------------------------------------------------------


@pytest.mark.parametrize(
    "request_event",
    [
        event("{not json"),
        event(""),
        event("null"),
        event("[]"),
        event('"text"'),
        event({}),
        event({"address": None}),
        event({"address": [ADDRESS]}),
        event({"address": "123 Example Street, Example City FL"}),  # free-form
        event({"address": ADDRESS, "extra": 1}),
        event({"address": ADDRESS, "include_candidates": "yes"}),
        event({"address": ADDRESS, "include_candidates": 1}),
        event(with_address(zip="32601")),
        event(with_address(state=12)),
        event(with_address(address2=None)),
        *(
            event({"address": {k: v for k, v in ADDRESS.items() if k != missing}})
            for missing in ("address1", "city", "state", "postal_code", "country")
        ),
        event('{"address": {"city": "A", "city": "B"}}'),
        event("[" * 4000),
        event(" " * 5000),
        event("%%%", isBase64Encoded=True),
        event("/w==", isBase64Encoded=True),  # not UTF-8
        event("\ud800"),
        {"no": "body"},
        None,
    ],
)
def test_malformed_requests_are_400_and_touch_nothing(call, spy, request_event):
    status, body, _ = call(request_event)
    assert status == 400
    assert body["error"]["code"] == "MALFORMED_REQUEST"
    assert body["request_id"] == "lambda-request-1"
    assert spy.calls == []


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"country": "CA"}, "country"),
        ({"state": "PR"}, "state"),
        ({"postal_code": "ABCDE"}, "postal_code"),
        ({"address1": "..."}, "address1"),
        ({"address1": ""}, "address1"),
        ({"address2": "4B"}, "address"),
        ({"city": "\ud800"}, "city"),
    ],
)
def test_unsupported_addresses_are_422_and_touch_nothing(call, spy, changes, field):
    status, body, _ = call(event(with_address(**changes) | {"include_candidates": True}))
    assert status == 422
    assert (body["error"]["code"], body["error"]["field"]) == ("INVALID_ADDRESS", field)
    assert spy.calls == []


@pytest.mark.parametrize(("field", "refused", "plain"), LOOKALIKE_SPELLINGS)
def test_lookalike_never_reaches_the_plain_location(
    call, spy, dynamodb, caplog, field, refused, plain
):
    plain_request = event(with_address(**lookalike_address(field, plain)))
    status, minted, _ = call(plain_request)
    assert status == 201
    spy.calls.clear()
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        status, body, _ = call(
            event(
                with_address(**lookalike_address(field, refused))
                | {"include_candidates": True}
            )
        )
    assert (status, body["error"]["code"]) == (422, "INVALID_ADDRESS")
    assert spy.calls == []  # nothing looked up, suggested or written
    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 2  # one lock, one location
    assert minted["location_id"] not in json.dumps(body)
    assert len(caplog.records) == 1
    # json.dumps escapes non-ASCII text, so look for both forms of it.
    exposed = json.dumps(body) + caplog.text
    for private in (refused, json.dumps(refused)[1:-1], plain, "Example", "32601"):
        if len(private) > 2:  # "US" and "FL" are also ordinary message text
            assert private not in exposed

    status, found, _ = call(plain_request)
    assert (status, found["location_id"]) == (200, minted["location_id"])


# -- failure ----------------------------------------------------------------


def test_transient_outage_is_503_with_retry_after(call, spy):
    spy.before["transact_write_items"] = [canceled("ThrottlingError", "None")] * 9
    status, body, headers = call(event({"address": ADDRESS}))
    assert (status, headers["retry-after"]) == (503, "1")
    assert "Throttling" not in json.dumps(body)


def test_permanent_dependency_failure_is_a_generic_500(call, spy):
    spy.before["get_item"] = [client_error("AccessDeniedException", "GetItem")]
    status, body, _ = call(event({"address": ADDRESS}))
    assert (status, body["error"]["code"]) == (500, "INTERNAL_ERROR")
    assert "AccessDenied" not in json.dumps(body)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (IntegrityError("secret detail"), "INTEGRITY_FAILURE"),
        (RuntimeError("123 Example Street"), "INTERNAL_ERROR"),
        (KeyError("TABLE_NAME"), "INTERNAL_ERROR"),
    ],
)
def test_internal_errors_reveal_nothing(call, caplog, error, code):
    def broken_provider():
        raise error

    with caplog.at_level(logging.INFO):
        status, body, _ = call(event({"address": ADDRESS}), broken_provider)
    assert (status, body["error"]["code"]) == (500, code)
    assert str(error) not in json.dumps(body) + caplog.text
    assert type(error).__name__ in caplog.text


# -- logging ----------------------------------------------------------------


def test_logs_are_structured_and_free_of_addresses(call, spy, caplog):
    spy.before["query"] = [client_error("ThrottlingException", "Query")]
    with caplog.at_level(logging.DEBUG, logger="location_resolver"):
        call(event({"address": ADDRESS, "include_candidates": True}))
        call(event(with_address(address1="999 Secret Parenthetical (Rd)")))
        call(event("{broken 999 Secret"))
    lines = [json.loads(entry.message) for entry in caplog.records
             if entry.name == "location_resolver"]  # fmt: skip
    assert lines[0] == {
        "event": "resolve_location",
        "request_id": "lambda-request-1",
        "api_request_id": "api-request-1",
        "result": "MINTED_NEW",
        "write_attempts": 1,
        "candidate_status": "UNAVAILABLE",
        "candidate_count": 0,
        "candidate_failure": "DependencyUnavailableError:ThrottlingException",
        "status_code": 201,
    }
    assert [line["status_code"] for line in lines] == [201, 422, 400]
    text = json.dumps(lines).upper()
    for private in ("EXAMPLE", "SECRET", "32601", "4B"):
        assert private not in text


# -- wiring -----------------------------------------------------------------


def test_lambda_handler_builds_one_resolver_from_the_environment(dynamodb, monkeypatch):
    monkeypatch.setenv("TABLE_NAME", TABLE_NAME)
    monkeypatch.setenv("GSI1_NAME", INDEX_NAME)
    location_resolver.get_resolver.cache_clear()
    context = SimpleNamespace(
        aws_request_id="r-1", get_remaining_time_in_millis=lambda: 10_000
    )
    try:
        first = location_resolver.lambda_handler(event({"address": ADDRESS}), context)
        second = location_resolver.lambda_handler(event({"address": ADDRESS}), context)
        assert (first["statusCode"], second["statusCode"]) == (201, 200)
        assert location_resolver.get_resolver.cache_info().misses == 1
    finally:
        location_resolver.get_resolver.cache_clear()
