"""Persistence tests against moto, an in-process DynamoDB emulator.

They prove which requests we send and how we react to each reply. They do not
prove DynamoDB's own isolation, throttling, or IAM behavior.
"""

from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from botocore.exceptions import ReadTimeoutError
from botocore.stub import Stubber

import repository as repo
from errors import (
    DependencyError,
    DependencyUnavailableError,
    IntegrityError,
    LocationIdCollisionError,
)
from location_model import Location
from normalization import NORMALIZATION_VERSION, standardize
from repository import DynamoLocationRepository
from support import (
    INDEX_NAME,
    TABLE_NAME,
    SpyClient,
    canceled,
    client_error,
    submitted,
)


def make_location(location_id="id-1", **changes) -> Location:
    address = submitted(**changes)
    return Location(
        location_id=location_id,
        address=standardize(address),
        first_submission=address,
        normalization_version=NORMALIZATION_VERSION,
        created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )


def make_repository(client, sleeps=None) -> DynamoLocationRepository:
    return DynamoLocationRepository(
        client,
        table_name=TABLE_NAME,
        index_name=INDEX_NAME,
        sleep=(sleeps if sleeps is not None else []).append,
    )


def all_items(client) -> list[dict]:
    """Read the raw table. Only tests scan; the application never does."""
    return client.scan(TableName=TABLE_NAME)["Items"]


# -- storing and reading ----------------------------------------------------


def test_claim_writes_exactly_the_two_documented_items(dynamodb):
    location = make_location()
    claim = make_repository(dynamodb).claim(location)
    assert (claim.created, claim.attempts) == (True, 1)

    items = {item["SK"]["S"]: item for item in all_items(dynamodb)}
    assert set(items) == {"UNIQUE", "METADATA"}
    lock, stored = items["UNIQUE"], items["METADATA"]
    assert lock == {
        "PK": {"S": f"LOC_HASH#v1#{location.identity.digest}"},
        "SK": {"S": "UNIQUE"},
        "entity_type": {"S": "LOCATION_LOCK"},
        "location_id": {"S": "id-1"},
        "canonical": {"S": location.identity.canonical},
        "identity_version": {"S": "v1"},
    }
    assert stored["PK"] == {"S": "LOC#id-1"}
    assert stored["GSI1PK"] == {"S": "ZIP#32601"}
    assert stored["GSI1SK"] == {"S": "LOC#id-1"}
    assert stored["standardized_address"]["M"]["unit"] == {"S": "APT 4B"}
    assert stored["first_submission"]["M"]["address1"] == {"S": "123 Example Street"}


def test_transaction_request_shape(spy):
    make_repository(spy).claim(make_location())
    [request] = spy.requests("transact_write_items")
    puts = [entry["Put"] for entry in request["TransactItems"]]
    assert [put["Item"]["SK"]["S"] for put in puts] == ["UNIQUE", "METADATA"]
    assert all(put["ConditionExpression"] == "attribute_not_exists(PK)" for put in puts)
    assert request["ClientRequestToken"] == "id-1"


def test_round_trip_restores_every_field(dynamodb):
    location = make_location(address2=None, postal_code="00501-0001")
    repository = make_repository(dynamodb)
    repository.claim(location)
    found = repository.find_exact(location.identity)
    # Location equality looks at the ID only, so compare the fields by hand.
    for name in ("location_id", "address", "first_submission", "created_at"):
        assert getattr(found, name) == getattr(location, name)


def test_exact_lookup_uses_full_keys_and_strong_reads(spy):
    repository = make_repository(spy)
    assert repository.find_exact(make_location().identity) is None
    repository.claim(make_location())
    repository.find_exact(make_location().identity)
    requests = spy.requests("get_item")
    assert len(requests) == 1 + 2  # a miss reads the lock; a hit reads both
    for request in requests:
        assert set(request["Key"]) == {"PK", "SK"}
        assert request["ConsistentRead"] is True


def test_requests_are_valid_for_the_real_service_model(dynamodb):
    """Stubber checks parameters against botocore's own DynamoDB definition."""
    with Stubber(dynamodb) as stubber:
        stubber.add_response("transact_write_items", {})
        stubber.add_response("get_item", {})
        repository = make_repository(dynamodb)
        assert repository.claim(make_location()).created
        assert repository.find_exact(make_location().identity) is None
        stubber.assert_no_pending_responses()


def test_floats_are_refused_at_the_serialization_boundary():
    with pytest.raises(TypeError):
        repo.serialize({"score": 97.5})
    assert repo.serialize({"score": Decimal("97.5")}) == {"score": {"N": "97.5"}}


# -- races and canceled transactions ----------------------------------------


def test_same_fingerprint_race_returns_the_winner(dynamodb, spy):
    rival = make_location("rival")
    spy.before["transact_write_items"] = [
        lambda: make_repository(dynamodb).claim(rival)
    ]
    claim = make_repository(spy).claim(make_location("late"))
    assert (claim.created, claim.location.location_id) == (False, "rival")
    assert len(all_items(dynamodb)) == 2  # the loser left nothing behind


def test_different_fingerprints_are_not_deduplicated(dynamodb):
    """Documented behavior: a building and its unit are two locations."""
    repository = make_repository(dynamodb)
    assert repository.claim(make_location("a")).created
    assert repository.claim(make_location("b", address2=None)).created


def test_id_collision_overwrites_nothing(dynamodb):
    repository = make_repository(dynamodb)
    repository.claim(make_location("same"))
    before = all_items(dynamodb)
    with pytest.raises(LocationIdCollisionError):
        repository.claim(make_location("same", address2="Apt 9"))
    assert all_items(dynamodb) == before


def test_transient_cancellation_is_retried_until_it_succeeds(dynamodb, spy):
    sleeps = []
    spy.before["transact_write_items"] = [canceled("TransactionConflict", "None")]
    claim = make_repository(spy, sleeps).claim(make_location())
    assert (claim.created, claim.attempts, len(sleeps)) == (True, 2, 1)
    # Without a winner, the retry reads the lock again first.
    assert spy.counts == {"transact_write_items": 2, "get_item": 1}


def test_retries_are_bounded_and_leave_nothing_behind(dynamodb, spy):
    sleeps = []
    spy.before["transact_write_items"] = [canceled("ThrottlingError", "None")] * 9
    with pytest.raises(DependencyUnavailableError) as caught:
        make_repository(spy, sleeps).claim(make_location())
    assert caught.value.attempts == repo.MAX_WRITE_ATTEMPTS == 3
    assert spy.counts["transact_write_items"] == 3
    assert len(sleeps) == 2  # no pointless sleep after the final attempt
    assert all_items(dynamodb) == []


def test_no_retry_starts_when_time_is_short(spy):
    spy.before["transact_write_items"] = [canceled("TransactionConflict", "None")] * 9
    with pytest.raises(DependencyUnavailableError):
        make_repository(spy).claim(make_location(), time_left=lambda: 1.0)
    assert spy.counts["transact_write_items"] == 1


def test_nonretryable_cancellation_without_a_winner_fails_at_once(spy):
    spy.before["transact_write_items"] = [canceled("ValidationError", "None")]
    with pytest.raises(DependencyError) as caught:
        make_repository(spy).claim(make_location())
    assert not isinstance(caught.value, DependencyUnavailableError)
    assert "ValidationError" in caught.value.code
    assert spy.counts == {"transact_write_items": 1, "get_item": 1}


def test_rejected_write_is_not_retried(spy):
    spy.before["transact_write_items"] = [
        client_error("AccessDeniedException", "TransactWriteItems")
    ]
    with pytest.raises(DependencyError) as caught:
        make_repository(spy).claim(make_location())
    assert caught.value.code == "AccessDeniedException"
    assert spy.counts == {"transact_write_items": 1}


def test_lost_reply_is_recognized_as_our_own_commit(dynamodb, spy):
    location = make_location()

    def commit_then_time_out():
        make_repository(dynamodb).claim(location)
        raise ReadTimeoutError(endpoint_url="https://example.invalid")

    spy.before["transact_write_items"] = [commit_then_time_out]
    claim = make_repository(spy).claim(location)
    assert (claim.created, claim.location.location_id) == (True, "id-1")


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (canceled("None", "ConditionalCheckFailed"), repo.FailureKind.ID_COLLISION),
        (canceled("ConditionalCheckFailed", "None"), repo.FailureKind.RETRYABLE),
        (canceled("ProvisionedThroughputExceeded", "None"), repo.FailureKind.RETRYABLE),
        (canceled("SomethingNew", "None"), repo.FailureKind.CANCELED),
        (canceled(), repo.FailureKind.CANCELED),
        (client_error("ThrottlingException", "x"), repo.FailureKind.RETRYABLE),
        (client_error("TransactionInProgressException", "x"), repo.FailureKind.RETRYABLE),
        (client_error("ValidationException", "x"), repo.FailureKind.REJECTED),
    ],
)
def test_write_failure_classification(error, kind):
    assert repo.classify_write_failure(error).kind is kind


# -- integrity --------------------------------------------------------------


def tamper(client, location, sort_key, **changes):
    key = (
        repo.lock_key(location.identity)
        if sort_key == "UNIQUE"
        else repo.location_key(location.location_id)
    )
    item = client.get_item(TableName=TABLE_NAME, Key=repo.serialize(key))["Item"]
    client.put_item(TableName=TABLE_NAME, Item=item | repo.serialize(changes))


@pytest.mark.parametrize(
    ("sort_key", "changes"),
    [
        # The first case is what a SHA-256 collision would look like.
        ("UNIQUE", {"canonical": '["v1","someone else"]'}),
        ("UNIQUE", {"identity_version": "v0"}),
        ("UNIQUE", {"location_id": "missing"}),
        ("UNIQUE", {"location_id": None}),
        ("METADATA", {"canonical": '["v1","edited"]'}),
        ("METADATA", {"created_at": "not a date"}),
        ("METADATA", {"standardized_address": {"street": "123 EXAMPLE ST"}}),
        ("METADATA", {"location_id": "another"}),
    ],
)
def test_contradictory_records_are_an_integrity_failure(dynamodb, sort_key, changes):
    location = make_location()
    repository = make_repository(dynamodb)
    repository.claim(location)
    tamper(dynamodb, location, sort_key, **changes)
    with pytest.raises(IntegrityError):
        repository.find_exact(location.identity)


def test_lock_pointing_at_another_address_is_an_integrity_failure(dynamodb):
    repository = make_repository(dynamodb)
    first, second = make_location("a"), make_location("b", address2="Apt 9")
    repository.claim(first)
    repository.claim(second)
    tamper(dynamodb, first, "UNIQUE", location_id="b")
    with pytest.raises(IntegrityError):
        repository.find_exact(first.identity)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (client_error("ThrottlingException", "GetItem"), DependencyUnavailableError),
        (client_error("ResourceNotFoundException", "GetItem"), DependencyError),
        (ReadTimeoutError(endpoint_url="x"), DependencyUnavailableError),
    ],
)
def test_read_errors_are_translated(spy, error, expected):
    spy.before["get_item"] = [error]
    with pytest.raises(DependencyError) as caught:
        make_repository(spy).find_exact(make_location().identity)
    assert type(caught.value) is expected


# -- candidate pages --------------------------------------------------------


def test_candidate_pages_follow_the_continuation_key(spy):
    repository = make_repository(spy)
    for number in range(5):
        repository.claim(make_location(f"id-{number}", address2=f"Apt {number}"))
    repository.claim(make_location("elsewhere", postal_code="32602"))

    pages = list(repository.iter_candidate_pages("32601", page_size=2))
    assert [len(page.records) for page in pages] == [2, 2, 1]
    assert [page.has_more for page in pages] == [True, True, False]
    ids = Counter(item.location_id for page in pages for item in page.records)
    assert ids == Counter(f"id-{number}" for number in range(5))

    requests = spy.requests("query")
    assert "ExclusiveStartKey" in requests[1]
    for request in requests:
        assert request["IndexName"] == INDEX_NAME
        assert "ConsistentRead" not in request  # not supported on a GSI
    assert "scan" not in spy.counts


def test_a_page_is_queried_only_when_asked_for(spy):
    repository = make_repository(spy)
    for number in range(3):
        repository.claim(make_location(f"id-{number}", address2=f"Apt {number}"))
    pages = repository.iter_candidate_pages("32601", page_size=1)
    assert spy.requests("query") == []  # creating a generator does no work
    next(pages)
    assert len(spy.requests("query")) == 1


def test_index_is_sparse_and_omits_the_submission(dynamodb):
    make_repository(dynamodb).claim(make_location())
    response = dynamodb.query(
        TableName=TABLE_NAME,
        IndexName=INDEX_NAME,
        KeyConditionExpression="GSI1PK = :zip",
        ExpressionAttributeValues={":zip": {"S": "ZIP#32601"}},
    )
    [item] = response["Items"]  # the lock item is absent
    assert set(item) == {
        "PK", "SK", "GSI1PK", "GSI1SK", "location_id", "standardized_address"
    }  # fmt: skip


def test_malformed_index_item_is_an_integrity_failure(dynamodb):
    repository = make_repository(dynamodb)
    location = make_location()
    repository.claim(location)
    tamper(dynamodb, location, "METADATA", standardized_address={"street": "?"})
    with pytest.raises(IntegrityError):
        next(repository.iter_candidate_pages("32601", page_size=5))


def test_two_repositories_share_only_the_table(dynamodb):
    first, second = (make_repository(SpyClient(dynamodb)) for _ in range(2))
    assert first.claim(make_location("a")).created
    claim = second.claim(make_location("b"))
    assert (claim.created, claim.location.location_id) == (False, "a")
