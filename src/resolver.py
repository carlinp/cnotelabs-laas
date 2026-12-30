"""The application service: decide whether an address is known or new.

This module knows the order of the steps and nothing about DynamoDB or HTTP.
It talks to storage through ``LocationRepository``, a Protocol, so any object
with matching methods will do. No inheritance is needed.
"""

import math
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import islice
from typing import Protocol

from errors import DependencyError, IntegrityError, LocationIdCollisionError
from location_model import (
    CanonicalIdentity,
    Location,
    StandardizedAddress,
    SubmittedAddress,
)
from matching import Candidate, CandidateRecord, rank_candidates
from normalization import NORMALIZATION_VERSION, standardize

# At most 4 pages of 25: a learning-lab budget, not a tuned value.
CANDIDATE_PAGE_SIZE = 25
MAX_CANDIDATE_PAGES = 4
# Optional work stops while this much time is left, so minting can still finish.
MINT_RESERVE_SECONDS = 5.0
MAX_ID_ATTEMPTS = 3

TimeLeft = Callable[[], float]


def unlimited_time() -> float:
    """The default time budget, for the REPL and for tests."""
    return math.inf


class ResolutionStatus(StrEnum):
    MINTED_NEW = "MINTED_NEW"
    EXISTING_EXACT = "EXISTING_EXACT"


class DiscoveryStatus(StrEnum):
    """How far to trust a candidate list, and above all an empty one."""

    COMPLETE = "COMPLETE"  # every index page was read
    TRUNCATED = "TRUNCATED"  # the budget ended before the index did
    PARTIAL = "PARTIAL"  # a later page failed, so earlier pages are shown
    UNAVAILABLE = "UNAVAILABLE"  # nothing could be read; NOT "no matches"
    SKIPPED_EXACT_MATCH = "SKIPPED_EXACT_MATCH"  # the answer was already exact


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidatePage:
    records: tuple[CandidateRecord, ...]
    has_more: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class Claim:
    """The result of trying to store a location.

    ``location`` is whatever the table now holds, which may be the record of
    another caller who got there first.
    """

    location: Location
    created: bool
    attempts: int


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidateDiscovery:
    status: DiscoveryStatus
    candidates: tuple[Candidate, ...] = ()
    failure: str | None = None  # an address-free label, for logs only


@dataclass(frozen=True, slots=True, kw_only=True)
class Resolution:
    status: ResolutionStatus
    location: Location
    discovery: CandidateDiscovery | None = None
    write_attempts: int = 0


class LocationRepository(Protocol):
    """What the resolver needs from storage."""

    def find_exact(self, identity: CanonicalIdentity) -> Location | None:
        """Return the stored location with exactly this identity, if any."""
        ...

    def claim(self, location: Location, *, time_left: TimeLeft) -> Claim:
        """Store the location unless its identity is already taken."""
        ...

    def iter_candidate_pages(
        self, zip5: str, *, page_size: int
    ) -> Iterator[CandidatePage]:
        """Lazily yield pages of the locations in one ZIP code."""
        ...


def new_location_id() -> str:
    return str(uuid.uuid4())


def utc_now() -> datetime:
    return datetime.now(UTC)


class LocationResolver:
    """Resolves submitted addresses to stable location IDs."""

    def __init__(
        self,
        repository: LocationRepository,
        *,
        id_factory: Callable[[], str] = new_location_id,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repository = repository
        self._id_factory = id_factory
        self._clock = clock

    def resolve(
        self,
        submitted: SubmittedAddress,
        *,
        include_candidates: bool = False,
        time_left: TimeLeft = unlimited_time,
    ) -> Resolution:
        """Return the existing location for an address, or mint a new one."""
        address = standardize(submitted)  # raises before any storage call

        existing = self._repository.find_exact(CanonicalIdentity.of(address))
        if existing is not None:
            skipped = CandidateDiscovery(status=DiscoveryStatus.SKIPPED_EXACT_MATCH)
            return Resolution(
                status=ResolutionStatus.EXISTING_EXACT,
                location=existing,
                discovery=skipped if include_candidates else None,
            )

        # Candidates are hints. Whatever they score, the mint below goes ahead.
        discovery = self._discover(address, time_left) if include_candidates else None
        claim = self._mint(address, submitted, time_left)
        return Resolution(
            status=(
                ResolutionStatus.MINTED_NEW
                if claim.created
                else ResolutionStatus.EXISTING_EXACT
            ),
            location=claim.location,
            discovery=discovery,
            write_attempts=claim.attempts,
        )

    def _mint(
        self,
        address: StandardizedAddress,
        submitted: SubmittedAddress,
        time_left: TimeLeft,
    ) -> Claim:
        for _ in range(MAX_ID_ATTEMPTS):
            location = Location(
                location_id=self._id_factory(),
                address=address,
                first_submission=submitted,
                normalization_version=NORMALIZATION_VERSION,
                created_at=self._clock(),
            )
            try:
                return self._repository.claim(location, time_left=time_left)
            except LocationIdCollisionError:
                continue  # practically impossible with UUID4, but never overwrite
        raise IntegrityError("could not generate an unused location ID")

    def _discover(
        self, address: StandardizedAddress, time_left: TimeLeft
    ) -> CandidateDiscovery:
        if time_left() < MINT_RESERVE_SECONDS:
            return CandidateDiscovery(
                status=DiscoveryStatus.UNAVAILABLE, failure="TimeBudget"
            )
        records: list[CandidateRecord] = []
        pages_read = 0
        has_more = False
        failure = None
        pages = self._repository.iter_candidate_pages(
            address.zip5, page_size=CANDIDATE_PAGE_SIZE
        )
        try:
            # The generator could walk the whole ZIP code. islice stops asking,
            # and a page nobody asks for is a Query that is never sent.
            for page in islice(pages, MAX_CANDIDATE_PAGES):
                records.extend(page.records)
                pages_read += 1
                has_more = page.has_more
                if time_left() < MINT_RESERVE_SECONDS:
                    break
        except DependencyError as error:
            failure = f"{type(error).__name__}:{error.code}"
        except IntegrityError as error:
            failure = type(error).__name__

        if failure:
            status = DiscoveryStatus.PARTIAL if pages_read else DiscoveryStatus.UNAVAILABLE
        elif has_more:
            status = DiscoveryStatus.TRUNCATED
        else:
            status = DiscoveryStatus.COMPLETE
        return CandidateDiscovery(
            status=status, candidates=rank_candidates(address, records), failure=failure
        )
