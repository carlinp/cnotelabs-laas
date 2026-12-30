"""Service tests with an in-memory repository, plus operation counts on moto."""

import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import count

import pytest

import resolver as service
from errors import (
    DependencyUnavailableError,
    IntegrityError,
    InvalidAddressError,
    LocationIdCollisionError,
)
from repository import DynamoLocationRepository
from resolver import (
    CandidatePage,
    DiscoveryStatus,
    LocationResolver,
    ResolutionStatus,
)
from support import (
    INDEX_NAME,
    TABLE_NAME,
    InMemoryLocationRepository,
    record,
    submitted,
)


@pytest.fixture
def store():
    return InMemoryLocationRepository()


def dynamo_resolver(client) -> LocationResolver:
    return LocationResolver(
        DynamoLocationRepository(client, table_name=TABLE_NAME, index_name=INDEX_NAME)
    )


def page(*records, has_more=False):
    return CandidatePage(records=records, has_more=has_more)


# -- exact resolution -------------------------------------------------------


def test_second_request_returns_the_stored_location(store):
    first = LocationResolver(store).resolve(submitted())
    # A separate service instance, and a different spelling of the address.
    second = LocationResolver(store).resolve(submitted(address1="123 example st."))

    assert first.status is ResolutionStatus.MINTED_NEW
    assert second.status is ResolutionStatus.EXISTING_EXACT
    assert second.location.location_id == first.location.location_id
    # Provenance still shows what the first caller typed.
    assert second.location.first_submission.address1 == "123 Example Street"


def test_exact_hit_survives_a_new_client_and_service(dynamodb):
    first = dynamo_resolver(dynamodb).resolve(submitted())
    second = dynamo_resolver(dynamodb).resolve(submitted(address2="APARTMENT 4b"))
    assert second.status is ResolutionStatus.EXISTING_EXACT
    assert second.location.location_id == first.location.location_id
    assert second.location.first_submission == submitted()


def test_invalid_address_never_touches_storage(store):
    with pytest.raises(InvalidAddressError):
        LocationResolver(store).resolve(submitted(state="PR"), include_candidates=True)
    assert store.calls == []


def test_concurrent_identical_requests_converge(store):
    """The in-memory lock plays DynamoDB here, so this checks OUR logic only."""
    workers = 8
    barrier = threading.Barrier(workers)

    def resolve(_):
        barrier.wait()
        return LocationResolver(store).resolve(submitted())

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(resolve, range(workers)))
    assert len({result.location.location_id for result in results}) == 1
    statuses = [result.status for result in results]
    assert statuses.count(ResolutionStatus.MINTED_NEW) == 1


def test_id_collision_gets_a_new_id(dynamodb):
    ids = iter(["taken", "taken", "fresh"])
    repository = DynamoLocationRepository(
        dynamodb, table_name=TABLE_NAME, index_name=INDEX_NAME
    )
    resolver = LocationResolver(repository, id_factory=lambda: next(ids))
    resolver.resolve(submitted())
    result = resolver.resolve(submitted(address2="Apt 9"))
    assert result.location.location_id == "fresh"


def test_id_collisions_are_bounded(store, monkeypatch):
    attempts = count()

    def always_collides(location, *, time_left):
        next(attempts)
        raise LocationIdCollisionError("synthetic")

    monkeypatch.setattr(store, "claim", always_collides)
    with pytest.raises(IntegrityError):
        LocationResolver(store).resolve(submitted())
    assert next(attempts) == service.MAX_ID_ATTEMPTS


# -- candidate discovery ----------------------------------------------------


def test_similar_unit_is_suggested_but_never_reused(store):
    store.pages = [page(record("neighbor", address2="Apt 4C"))]
    result = LocationResolver(store).resolve(submitted(), include_candidates=True)
    [candidate] = result.discovery.candidates
    assert candidate.record.location_id == "neighbor"
    assert candidate.similarity_score > 95
    assert result.status is ResolutionStatus.MINTED_NEW
    assert result.location.location_id != "neighbor"


def test_discovery_is_skipped_unless_useful(store):
    resolver = LocationResolver(store)
    assert resolver.resolve(submitted()).discovery is None
    hit = resolver.resolve(submitted(), include_candidates=True)
    assert hit.discovery.status is DiscoveryStatus.SKIPPED_EXACT_MATCH
    assert "query_page" not in store.calls


def test_page_budget_stops_the_generator(store):
    store.pages = [page(has_more=True)] * 50
    result = LocationResolver(store).resolve(submitted(), include_candidates=True)
    assert result.discovery.status is DiscoveryStatus.TRUNCATED
    assert store.calls.count("query_page") == service.MAX_CANDIDATE_PAGES


OUTAGE = DependencyUnavailableError("Query", "ThrottlingException")


@pytest.mark.parametrize(
    ("pages", "status", "found"),
    [
        ([page()], DiscoveryStatus.COMPLETE, 0),
        ([OUTAGE], DiscoveryStatus.UNAVAILABLE, 0),
        ([IntegrityError("synthetic")], DiscoveryStatus.UNAVAILABLE, 0),
        (
            [page(record("a", address2="Apt 4C"), has_more=True), OUTAGE],
            DiscoveryStatus.PARTIAL,
            1,
        ),
    ],
)
def test_discovery_outcome_is_explicit_and_never_blocks_minting(
    store, pages, status, found
):
    store.pages = pages
    result = LocationResolver(store).resolve(submitted(), include_candidates=True)
    assert result.discovery.status is status
    assert len(result.discovery.candidates) == found
    assert result.status is ResolutionStatus.MINTED_NEW


def test_discovery_yields_to_minting_when_time_is_short(store):
    result = LocationResolver(store).resolve(
        submitted(), include_candidates=True, time_left=lambda: 4.0
    )
    assert result.discovery.status is DiscoveryStatus.UNAVAILABLE
    assert "query_page" not in store.calls
    assert result.status is ResolutionStatus.MINTED_NEW


def test_failed_write_is_not_masked_by_discovery(spy):
    from support import canceled

    spy.before["transact_write_items"] = [canceled("ThrottlingError", "None")] * 9
    with pytest.raises(DependencyUnavailableError):
        dynamo_resolver(spy).resolve(submitted(), include_candidates=True)


# -- measured operation counts ----------------------------------------------


@pytest.mark.parametrize(
    ("already_stored", "include_candidates", "expected"),
    [
        (False, False, {"get_item": 1, "transact_write_items": 1}),
        (False, True, {"get_item": 1, "query": 1, "transact_write_items": 1}),
        (True, False, {"get_item": 2}),
        (True, True, {"get_item": 2}),
    ],
    ids=["miss", "miss+candidates", "hit", "hit+candidates"],
)
def test_operation_counts(spy, dynamodb, already_stored, include_candidates, expected):
    if already_stored:
        dynamo_resolver(dynamodb).resolve(submitted())
    dynamo_resolver(spy).resolve(submitted(), include_candidates=include_candidates)
    assert spy.counts == expected
