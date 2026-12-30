"""Ranking uses the real RapidFuzz library."""

from matching import (
    MAX_CANDIDATES,
    SIMILARITY_THRESHOLD,
    Difference,
    find_differences,
    rank_candidates,
    similarity,
)
from normalization import standardize
from support import record, submitted

TARGET = standardize(submitted())


def test_a_very_high_score_still_reports_the_different_unit():
    [candidate] = rank_candidates(TARGET, [record("a", address2="Apt 4C")])
    assert candidate.similarity_score > 95
    assert candidate.differences == (Difference.UNIT,)


def test_ranking_is_sorted_bounded_and_deterministic():
    records = [record(f"id-{n}", address2=f"Apt {n}") for n in range(10, 20)]
    records.append(record("best", postal_code="32601-1234"))
    ranked = rank_candidates(TARGET, records)
    assert ranked[0].record.location_id == "best"
    assert len(ranked) == MAX_CANDIDATES
    keys = [(-item.similarity_score, item.record.location_id) for item in ranked]
    assert keys == sorted(keys)
    assert ranked == rank_candidates(TARGET, reversed(records))


def test_implausible_records_are_dropped():
    others = [
        record("number", address1="124 Example Street"),
        record("fraction", address1="123 1/2 Example Street"),
        record("state", state="GA"),
        record("street", address1="123 Wholly Unrelated Boulevard", address2=None),
    ]
    assert rank_candidates(TARGET, others) == ()
    assert similarity(TARGET, others[-1].address) < SIMILARITY_THRESHOLD


def test_differences_separate_conflicting_from_missing_information():
    def differences(left, right):
        return find_differences(
            standardize(submitted(**left)), standardize(submitted(**right))
        )

    plus4 = {"postal_code": "32601-1234"}
    assert differences(plus4, {}) == ()
    assert differences(plus4, {"postal_code": "32601-9999"}) == (Difference.PLUS4,)
    assert differences({}, {"address2": None}) == (Difference.UNIT,)
    assert differences(
        {"address1": "123 N Example St"}, {"address1": "123 S Example St"}
    ) == (Difference.DIRECTION,)
    assert differences({}, {"city": "Example Town"}) == (Difference.CITY,)
