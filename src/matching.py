"""Rank similar addresses for a human to look at. Nothing here decides identity.

A score says how alike two strings look. It is not a probability that two
addresses are the same place: "APT 4B" and "APT 4C" are one character apart and
belong to different households. So a score never leads to reuse of an ID, and
structural differences are reported next to it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from rapidfuzz import fuzz

from location_model import StandardizedAddress

SIMILARITY_THRESHOLD = 75.0
MAX_CANDIDATES = 5


class Difference(StrEnum):
    """A structural disagreement that a high text score could hide."""

    UNIT = "UNIT"
    DIRECTION = "DIRECTION"
    PLUS4 = "PLUS4"
    CITY = "CITY"


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidateRecord:
    """The part of a stored location that the ZIP index carries."""

    location_id: str
    address: StandardizedAddress


@dataclass(frozen=True, slots=True, kw_only=True)
class Candidate:
    """A similar stored address, with the reasons it may still be different."""

    record: CandidateRecord
    similarity_score: float
    differences: tuple[Difference, ...]


def rank_candidates(
    target: StandardizedAddress, records: Iterable[CandidateRecord]
) -> tuple[Candidate, ...]:
    """Return the best-scoring plausible records, highest score first."""
    candidates = (
        Candidate(
            record=record,
            similarity_score=similarity(target, record.address),
            differences=find_differences(target, record.address),
        )
        for record in records
        if _is_plausible(target, record.address)
    )
    ranked = sorted(
        (item for item in candidates if item.similarity_score >= SIMILARITY_THRESHOLD),
        # The ID breaks ties so equal scores always come back in the same order.
        key=lambda item: (-item.similarity_score, item.record.location_id),
    )
    return tuple(ranked[:MAX_CANDIDATES])


def similarity(left: StandardizedAddress, right: StandardizedAddress) -> float:
    """Text similarity from 0 to 100, rounded to one decimal place."""
    return round(fuzz.ratio(_comparison_text(left), _comparison_text(right)), 1)


def find_differences(
    left: StandardizedAddress, right: StandardizedAddress
) -> tuple[Difference, ...]:
    """List the structural fields on which two addresses disagree."""
    # An absent ZIP+4 is missing information, not a contradiction. An absent
    # unit is different: a building is not the same place as one apartment.
    plus4_conflicts = None not in (left.plus4, right.plus4) and left.plus4 != right.plus4
    checks = (
        (Difference.UNIT, left.unit != right.unit),
        (Difference.DIRECTION, left.directions != right.directions),
        (Difference.PLUS4, plus4_conflicts),
        (Difference.CITY, left.city != right.city),
    )
    return tuple(difference for difference, found in checks if found)


def _is_plausible(left: StandardizedAddress, right: StandardizedAddress) -> bool:
    return left.house_number == right.house_number and left.state == right.state


def _comparison_text(address: StandardizedAddress) -> str:
    return " ".join(filter(None, (address.street, address.unit, address.city)))
