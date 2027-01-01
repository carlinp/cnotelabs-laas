"""V2 beside V1: same IDs and same stored shape, and nothing guessed.

Both versions go through the real handler, normalizer and repository, on moto.
"""

import json
import logging
import subprocess
import sys
from dataclasses import FrozenInstanceError, asdict
from pathlib import Path

import pytest

import location_resolver
from address_v2 import SubmittedAddressV2, to_v1
from errors import InsufficientAddressError, InvalidAddressError, UnsupportedAddressError
from location_model import CanonicalIdentity
from normalization import standardize
from repository import (
    DynamoLocationRepository,
    deserialize,
    location_from_item,
    serialize,
)
from resolver import LocationResolver
from support import INDEX_NAME, TABLE_NAME, client_error, submitted

V1_ADDRESS = asdict(submitted())
V2_ADDRESS = {
    "address_lines": ["123 Example Street", "Apt 4B"],
    "city": "Example City",
    "territory": "FL",
    "postal_code": "32601",
    "country_code": "US",
}
NO_REFERENCE = dict.fromkeys(
    ("location_qualifier", "location_identifier", "source_context")
)
DESTINATION = {
    "location_qualifier": "DE",
    "location_identifier": "0042",
    "source_context": "partner-A",
}
WAREHOUSE = {
    "location_qualifier": "WH",
    "location_identifier": "0042",
    "source_context": "partner-B",
}
CANONICAL = '["v1","US","FL","32601","EXAMPLE CITY","123 EXAMPLE ST","APT 4B"]'
DIGEST = "91f146bfb8cbf3c168dedb6bbec752a78b437d2e99cb9d6782bc5ea3a1517f30"

# Written out by hand, so a change to the writer cannot also change the test.
# This is the item shape of commit fb63e5d, before V2 existed.
STORED_BEFORE_V2 = [
    {
        "PK": f"LOC_HASH#v1#{DIGEST}",
        "SK": "UNIQUE",
        "entity_type": "LOCATION_LOCK",
        "location_id": "old-id",
        "canonical": CANONICAL,
        "identity_version": "v1",
    },
    {
        "PK": "LOC#old-id",
        "SK": "METADATA",
        "GSI1PK": "ZIP#32601",
        "GSI1SK": "LOC#old-id",
        "entity_type": "LOCATION",
        "location_id": "old-id",
        "standardized_address": {
            "street": "123 EXAMPLE ST",
            "unit": "APT 4B",
            "city": "EXAMPLE CITY",
            "state": "FL",
            "postal_code": "32601",
            "country": "US",
        },
        "first_submission": {
            "address1": "123 Example Street",
            "address2": "Apt 4B",
            "city": "Example City",
            "state": "FL",
            "postal_code": "32601",
            "country": "US",
        },
        "zip5": "32601",
        "canonical": CANONICAL,
        "identity_version": "v1",
        "normalization_version": "guard-2/scourgify-0.7.1/usaddress-0.5.16",
        "created_at": "2026-12-30T12:00:00+00:00",
    },
]


def v2(*lines, **changes) -> SubmittedAddressV2:
    fields = V2_ADDRESS | changes
    return SubmittedAddressV2(
        **fields | {"address_lines": lines or tuple(fields["address_lines"])}
    )


def post(client, version, address, **extra):
    """Send one request to the real handler; return (status, body)."""
    resolver = LocationResolver(
        DynamoLocationRepository(
            client, table_name=TABLE_NAME, index_name=INDEX_NAME, sleep=lambda _: None
        )
    )
    response = location_resolver.handle(
        {
            "routeKey": f"POST /{version}/locations/resolve",
            "requestContext": {"requestId": "api-1"},
            "body": json.dumps({"address": address} | extra),
        },
        resolver_provider=lambda: resolver,
        time_left=lambda: 10.0,
        request_id="lambda-1",
    )
    return response["statusCode"], json.loads(response["body"])


def stored_items(client) -> list[dict]:
    return [deserialize(item) for item in client.scan(TableName=TABLE_NAME)["Items"]]


# -- mapping ----------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        v2(),
        v2("123 Example Street Apt 4B"),
        v2("123 Example Street", "  ", "Apt 4B"),
        v2(territory="US-FL"),
        v2(territory="us-fl"),
        v2(**DESTINATION),
        v2(**WAREHOUSE),
    ],
)
def test_supported_us_input_has_the_v1_identity(address):
    identity = CanonicalIdentity.of(standardize(to_v1(address)))
    assert (identity.canonical, identity.digest) == (CANONICAL, DIGEST)


def test_mapping_passes_values_through_untouched():
    assert to_v1(v2()) == submitted()
    assert to_v1(v2("123 Example Street")) == submitted(address2=None)
    assert to_v1(v2(territory="US-FL")).state == "FL"


def test_different_references_are_different_submissions():
    assert v2(**DESTINATION) != v2(**WAREHOUSE)
    assert to_v1(v2(**DESTINATION)) == to_v1(v2(**WAREHOUSE))


def test_v2_submission_is_immutable_and_hashable():
    address = v2()
    with pytest.raises(FrozenInstanceError):
        address.city = "Elsewhere"
    assert len({address, v2()}) == 1


EMPTY = SubmittedAddressV2()


@pytest.mark.parametrize(
    ("address", "error", "field"),
    [
        (EMPTY, InsufficientAddressError, "country_code"),
        (v2(country_code=None), InsufficientAddressError, "country_code"),
        (v2(country_code=" "), InsufficientAddressError, "country_code"),
        (
            SubmittedAddressV2(territory="Scotland"),
            InsufficientAddressError,
            "country_code",
        ),
        (SubmittedAddressV2(**DESTINATION), InsufficientAddressError, "country_code"),
        (
            SubmittedAddressV2(country_code="US"),
            InsufficientAddressError,
            "address_lines",
        ),
        (v2(" ", ""), InsufficientAddressError, "address_lines"),
        (v2(city=None), InsufficientAddressError, "city"),
        (v2(territory=None), InsufficientAddressError, "territory"),
        (v2(postal_code=""), InsufficientAddressError, "postal_code"),
        (
            SubmittedAddressV2(country_code="GB", territory="GB-SCT"),
            UnsupportedAddressError,
            "country_code",
        ),
        (v2(country_code="DE"), UnsupportedAddressError, "country_code"),
        (v2(country_code="USA"), UnsupportedAddressError, "country_code"),
        (
            v2("123 Example Street", "Apt 4B", "Building 2"),
            UnsupportedAddressError,
            "address_lines",
        ),
    ],
)
def test_what_v1_cannot_express_is_refused(address, error, field):
    with pytest.raises(error) as caught:
        to_v1(address)
    assert caught.value.field == field


def test_all_missing_parts_are_named():
    with pytest.raises(InsufficientAddressError) as caught:
        to_v1(SubmittedAddressV2(country_code="US"))
    assert str(caught.value) == "missing: address_lines, city, territory, postal_code"


@pytest.mark.parametrize(
    "address",
    [
        v2("123 Example Street", "Apt 4\u1e02"),  # an accented B
        v2("123 Example Street", "Apt 4B\u0307"),
        v2("Acme Corp", "123 Example Street"),
        v2("Apt 4B", "123 Example Street"),
        v2("123 Example", "Street"),  # one street, split over two lines
        v2("123 N", "Example St"),
        v2("123 Example Street", "\t"),  # a control character, not a blank line
        v2(territory="Florida"),
        v2(territory="US-PR"),
        v2(territory="GB-FL"),
        v2(territory="U\u017f-FL"),  # U+017F is a long s; upper() makes it "S"
        v2(country_code="U\u017f"),
    ],
)
def test_the_v1_guard_still_decides(address):
    with pytest.raises(InvalidAddressError):
        standardize(to_v1(address))


# -- HTTP boundary ----------------------------------------------------------


def test_v2_returns_the_submission_and_says_it_is_not_stored(dynamodb):
    address = V2_ADDRESS | DESTINATION | {"territory": "US-FL"}
    status, body = post(dynamodb, "v2", address)
    assert (status, body["status"]) == (201, "MINTED_NEW")
    assert body["submission"] == address
    assert body["submission_stored"] is False
    # Nothing that only V2 knows may reach the table.
    text = json.dumps(stored_items(dynamodb))
    for absent in ("US-FL", "0042", "partner-A", "address_lines", "location_qualifier"):
        assert absent not in text


@pytest.mark.parametrize(
    ("address", "code", "field"),
    [
        ({"territory": "Scotland"}, "INSUFFICIENT_ADDRESS", "country_code"),
        ({"country_code": "US"}, "INSUFFICIENT_ADDRESS", "address_lines"),
        (DESTINATION, "INSUFFICIENT_ADDRESS", "country_code"),
        ({**V2_ADDRESS, "country_code": None}, "INSUFFICIENT_ADDRESS", "country_code"),
        ({}, "INSUFFICIENT_ADDRESS", "country_code"),
        (
            {"country_code": "GB", "territory": "GB-SCT", "city": "Edinburgh"},
            "UNSUPPORTED_ADDRESS",
            "country_code",
        ),
        (
            {**V2_ADDRESS, "address_lines": ["123 Example Street", "Apt 4B", "Dock 2"]},
            "UNSUPPORTED_ADDRESS",
            "address_lines",
        ),
        ({**V2_ADDRESS, "territory": "ZZ"}, "INVALID_ADDRESS", "territory"),
        (
            {**V2_ADDRESS, "address_lines": ["123 Example Street", "Apt 4\u1e02"]},
            "INVALID_ADDRESS",
            "address_lines",
        ),
        (
            {**V2_ADDRESS, "address_lines": ["123 Example Street", "4B"]},
            "INVALID_ADDRESS",
            "address_lines",
        ),
        ({**V2_ADDRESS, "country_code": "U\u017f"}, "INVALID_ADDRESS", "country_code"),
    ],
)
def test_unresolvable_v2_input_is_returned_and_touches_nothing(
    spy, address, code, field
):
    status, body = post(spy, "v2", address, include_candidates=True)
    assert status == 422
    assert (body["error"]["code"], body["error"]["field"]) == (code, field)
    nothing = {"address_lines": []} | dict.fromkeys(
        ("city", "territory", "postal_code", "country_code")
    )
    assert body["submission"] == nothing | NO_REFERENCE | address
    assert body["submission_stored"] is False
    assert "location_id" not in body
    assert spy.calls == []


@pytest.mark.parametrize(
    "address",
    [
        V1_ADDRESS,
        V2_ADDRESS | {"address_lines": "123 Example Street"},
        V2_ADDRESS | {"address_lines": ["123 Example Street", None]},
        V2_ADDRESS | {"address_lines": {"0": "123 Example Street"}},
        V2_ADDRESS | {"city": 5},
        V2_ADDRESS | {"location_identifier": 42},  # 42 is not "0042"
        V2_ADDRESS | {"location_id": "x"},
        None,
    ],
)
def test_malformed_v2_requests_are_400_and_touch_nothing(spy, address):
    status, body = post(spy, "v2", address)
    assert (status, body["error"]["code"]) == (400, "MALFORMED_REQUEST")
    assert spy.calls == []


def test_v2_body_on_the_v1_route_is_refused(spy):
    status, body = post(spy, "v1", V2_ADDRESS)
    assert (status, body["error"]["code"]) == (400, "MALFORMED_REQUEST")
    assert spy.calls == []


def test_v1_responses_gain_no_v2_fields(dynamodb):
    _, minted = post(dynamodb, "v1", V1_ADDRESS)
    assert set(minted) == {
        "status", "location_id", "standardized_address",
        "identity_version", "normalization_version",
    }  # fmt: skip
    _, refused = post(dynamodb, "v1", V1_ADDRESS | {"state": "ZZ"})
    assert set(refused) == {"error", "request_id"}
    assert refused["error"]["field"] == "state"


def test_v2_outage_returns_the_submission_for_a_retry(spy):
    spy.before["get_item"] = [client_error("ThrottlingException", "GetItem")]
    status, body = post(spy, "v2", V2_ADDRESS | DESTINATION)
    assert (status, body["error"]["code"]) == (503, "TEMPORARILY_UNAVAILABLE")
    assert body["submission"] == V2_ADDRESS | DESTINATION


def test_v2_logs_and_messages_hold_no_submitted_text(spy, caplog):
    secret = {
        "location_qualifier": "SECRETQ",
        "location_identifier": "SECRETID",
        "source_context": "SECRETCTX",
    }
    with caplog.at_level(logging.DEBUG, logger="location_resolver"):
        responses = [
            post(spy, "v2", V2_ADDRESS | secret),
            post(spy, "v2", V2_ADDRESS | secret | {"country_code": "GB"}),
            post(spy, "v2", V2_ADDRESS | secret | {"territory": "ZZ"}),
        ]
    lines = [json.loads(entry.message) for entry in caplog.records
             if entry.name == "location_resolver"]  # fmt: skip
    assert [line["status_code"] for line in lines] == [201, 422, 422]
    assert {line["api_version"] for line in lines} == {"v2"}
    text = json.dumps(lines + [body.get("error") for _, body in responses]).upper()
    for private in ("SECRET", "EXAMPLE", "32601", "4B"):
        assert private not in text


# -- both versions, one table -----------------------------------------------


@pytest.mark.parametrize(("first", "second"), [("v1", "v2"), ("v2", "v1")])
def test_either_version_finds_what_the_other_stored(spy, first, second):
    requests = {"v1": V1_ADDRESS, "v2": V2_ADDRESS | DESTINATION}
    status, minted = post(spy, first, requests[first])
    assert status == 201
    before = stored_items(spy)
    spy.calls.clear()

    status, found = post(spy, second, requests[second])
    assert (status, found["status"]) == (200, "EXISTING_EXACT")
    assert found["location_id"] == minted["location_id"]
    assert found["standardized_address"] == minted["standardized_address"]
    assert spy.counts == {"get_item": 2}  # no second lock, no write at all
    assert stored_items(spy) == before


def test_other_references_find_the_same_location(dynamodb):
    _, minted = post(dynamodb, "v2", V2_ADDRESS | DESTINATION)
    status, found = post(dynamodb, "v2", V2_ADDRESS | WAREHOUSE)
    assert (status, found["location_id"]) == (200, minted["location_id"])
    assert found["submission"]["location_qualifier"] == "WH"


def test_both_versions_write_the_same_item_shape(dynamodb):
    shapes = []
    for version, address in (("v1", V1_ADDRESS), ("v2", V2_ADDRESS | DESTINATION)):
        _, body = post(dynamodb, version, address)
        items = sorted(stored_items(dynamodb), key=lambda item: item["SK"])
        for item in items:
            dynamodb.delete_item(
                TableName=TABLE_NAME,
                Key={"PK": {"S": item["PK"]}, "SK": {"S": item["SK"]}},
            )
            item.pop("created_at", None)
        shapes.append(json.dumps(items).replace(body["location_id"], "ID"))
    assert shapes[0] == shapes[1]
    assert "first_submission" in shapes[0]


@pytest.mark.parametrize(("version", "address"), [("v1", V1_ADDRESS), ("v2", V2_ADDRESS)])
def test_items_stored_before_v2_are_still_found(dynamodb, version, address):
    for item in STORED_BEFORE_V2:
        dynamodb.put_item(TableName=TABLE_NAME, Item=serialize(item))
    status, found = post(dynamodb, version, address)
    assert (status, found["location_id"]) == (200, "old-id")
    assert sorted(stored_items(dynamodb), key=str) == sorted(STORED_BEFORE_V2, key=str)


def test_unknown_top_level_attribute_does_not_break_the_reader():
    """Where V2 metadata could go one day. Inside first_submission it would break."""
    item = STORED_BEFORE_V2[1]
    assert location_from_item(item | {"some_future_field": {"a": "b"}})


def test_units_stay_apart_across_versions(dynamodb):
    _, unit_b = post(dynamodb, "v1", V1_ADDRESS)
    status, unit_c = post(
        dynamodb,
        "v2",
        V2_ADDRESS | {"address_lines": ["123 Example Street", "Apt 4C"]},
        include_candidates=True,
    )
    assert (status, unit_c["status"]) == (201, "MINTED_NEW")
    [candidate] = unit_c["candidate_discovery"]["candidates"]
    assert candidate["location_id"] == unit_b["location_id"] != unit_c["location_id"]


@pytest.mark.parametrize(("loser", "winner"), [("v1", "v2"), ("v2", "v1")])
def test_race_between_versions_has_one_winner(spy, dynamodb, loser, winner):
    requests = {"v1": V1_ADDRESS, "v2": V2_ADDRESS}
    won = []
    # The rival commits after our lookup missed and before our own write.
    spy.before["transact_write_items"] = [
        lambda: won.append(post(dynamodb, winner, requests[winner]))
    ]
    status, body = post(spy, loser, requests[loser])
    [(winner_status, winner_body)] = won
    assert (winner_status, status) == (201, 200)
    assert body["location_id"] == winner_body["location_id"]
    assert len(stored_items(dynamodb)) == 2


def test_adapter_imports_without_the_aws_sdk():
    code = (
        "import sys, address_v2;"
        "sys.exit(any(name.startswith(('boto', 'aws_cdk')) for name in sys.modules))"
    )
    src = Path(__file__).resolve().parents[1] / "src"
    assert subprocess.run([sys.executable, "-c", code], cwd=src, check=False).returncode == 0
