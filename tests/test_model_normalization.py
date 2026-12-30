"""Pure tests of values and rules. The normalizer is the real library, not a mock."""

import dataclasses
import subprocess
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import pytest

import namedtuple_contrast
from errors import InvalidAddressError
from location_model import (
    CanonicalIdentity,
    Location,
    StandardizedAddress,
    SubmittedAddress,
)
from normalization import MAX_LENGTHS, NORMALIZATION_VERSION, standardize
from support import LOOKALIKE_SPELLINGS, lookalike_address, submitted

SRC = Path(__file__).resolve().parents[1] / "src"


def identity_of(**changes) -> CanonicalIdentity:
    return CanonicalIdentity.of(standardize(submitted(**changes)))


# -- the data model ---------------------------------------------------------


def test_value_objects_compare_by_content_not_by_object():
    first, second = submitted(), submitted()
    assert first is not second
    assert first == second
    assert len({first, second}) == 1  # equal values also hash equally


def test_values_are_immutable_and_have_no_instance_dict():
    address = standardize(submitted())
    with pytest.raises(dataclasses.FrozenInstanceError):
        address.city = "ELSEWHERE"
    assert not hasattr(address, "__dict__")  # the effect of slots=True


def test_fields_must_be_named():
    with pytest.raises(TypeError):
        SubmittedAddress("123 Example Street", "Example City")


def test_location_equality_is_identity_by_id():
    def location(location_id, **changes):
        return Location(
            location_id=location_id,
            address=standardize(submitted(**changes)),
            first_submission=submitted(**changes),
            normalization_version="test",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    assert location("a") == location("a", address2="Apt 9")
    assert location("a") != location("b")


@pytest.mark.parametrize(
    "bad",
    [
        {"street": ""},
        {"city": ""},
        {"unit": ""},
        {"state": "ZZ"},
        {"postal_code": "3260"},
        {"country": "CA"},
    ],
)
def test_an_invalid_standardized_address_cannot_exist(bad):
    with pytest.raises(ValueError):
        dataclasses.replace(standardize(submitted()), **bad)


def test_location_rejects_naive_timestamps():
    with pytest.raises(ValueError):
        Location(
            location_id="a",
            address=standardize(submitted()),
            first_submission=submitted(),
            normalization_version="test",
            created_at=datetime(2026, 1, 1),
        )


@pytest.mark.parametrize(
    ("street", "house_number", "directions"),
    [
        ("123 N EXAMPLE ST", "123", ("N",)),
        ("123 1/2 EXAMPLE ST", "123 1/2", ()),
        ("12-34 EXAMPLE ST SW", "12-34", ("SW",)),
        ("123A EXAMPLE ST", "123A", ()),
    ],
)
def test_derived_properties(street, house_number, directions):
    address = StandardizedAddress(
        street=street, city="EXAMPLE CITY", state="FL", postal_code="32601-1234"
    )
    assert address.house_number == house_number
    assert address.directions == directions
    assert (address.zip5, address.plus4) == ("32601", "1234")


def test_domain_modules_import_without_the_aws_sdk():
    code = (
        "import sys; import location_model, normalization, matching, resolver;"
        "sys.exit(any(name.startswith(('boto', 'aws_cdk')) for name in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code], cwd=SRC, check=False).returncode == 0


def test_namedtuple_example_runs(capsys):
    namedtuple_contrast.main()
    output = capsys.readouterr().out
    assert "namedtuple == plain tuple: True" in output
    assert "dataclass  == plain tuple: False" in output


# -- canonical identity -----------------------------------------------------


def test_canonical_text_and_fingerprint_are_pinned():
    """If this fails, "v1" changed meaning. Add a new version; do not edit it."""
    identity = identity_of()
    assert identity.canonical == (
        '["v1","US","FL","32601","EXAMPLE CITY","123 EXAMPLE ST","APT 4B"]'
    )
    assert identity.digest == (
        "91f146bfb8cbf3c168dedb6bbec752a78b437d2e99cb9d6782bc5ea3a1517f30"
    )


def test_normalization_version_names_the_installed_libraries():
    assert NORMALIZATION_VERSION == (
        f"guard-2/scourgify-{version('usaddress-scourgify')}"
        f"/usaddress-{version('usaddress')}"
    )


@pytest.mark.parametrize(
    ("changes", "digest"),
    [
        ({"address2": None}, "1da29acd38c6171cf6454777f337df27b7682e950c2acc0b55d2c16dc92a53de"),
        ({"address1": "12-34 N Example Ave"}, "7a94cf427398bf1e1ff15d3e899f8b8606dc9bfd290d763133cd51db30ad249d"),
        ({"address1": "123 1/2 Example St"}, "6ce5be3a2c91aca2839eea2e9f28efcafa3367cda37187282d9f83fed29dfd66"),
        ({"address2": "Unit 04", "postal_code": "00501-0001"}, "19beff26756ca14eb3358798e22d87c60fe78ef71d64dec20c1538a1d00cd8bc"),
        ({"address1": "123 Example\u00a0St"}, "91f146bfb8cbf3c168dedb6bbec752a78b437d2e99cb9d6782bc5ea3a1517f30"),
    ],
)
def test_fingerprints_from_guard_1_are_unchanged(changes, digest):
    """Recorded by running the D001 code, before accents were refused."""
    assert identity_of(**changes).digest == digest


def test_field_boundaries_are_part_of_the_identity():
    def canonical(street, unit):
        return CanonicalIdentity.of(
            StandardizedAddress(
                street=street,
                unit=unit,
                city="EXAMPLE CITY",
                state="FL",
                postal_code="32601",
            )
        ).canonical

    assert canonical("123 EXAMPLE ST", "APT 4B") != canonical("123 EXAMPLE ST APT 4B", None)
    assert canonical('1 A","B', None) != canonical("1 A", "B")


def test_input_dictionary_order_does_not_change_identity():
    fields = dataclasses.asdict(submitted())
    backwards = dict(reversed(fields.items()))
    assert list(fields) != list(backwards)
    assert CanonicalIdentity.of(
        standardize(SubmittedAddress(**fields))
    ) == CanonicalIdentity.of(standardize(SubmittedAddress(**backwards)))


# -- spellings that must converge -------------------------------------------


@pytest.mark.parametrize(
    "variant",
    [
        {"address1": "  123   EXAMPLE   street "},
        {"address1": "123 Example St."},
        {"address1": "123 Example Street,"},
        {"address2": "APARTMENT 4b"},
        {"address2": "Apt. #4B"},
        {"address1": "123 Example St, Apt 4B", "address2": None},
        {"city": "EXAMPLE  city", "state": "fl", "country": "us"},
    ],
)
def test_equivalent_spellings_share_an_identity(variant):
    assert identity_of(**variant) == identity_of()


def test_accents_and_inner_apostrophes_are_refused_by_policy():
    # Until guard-2 these were folded to "123 PENA ST" and "123 OBRIEN ST".
    with pytest.raises(InvalidAddressError):
        standardize(submitted(address1="123 Peña St"))
    with pytest.raises(InvalidAddressError):
        standardize(submitted(address1="123 O'Brien St"))


def test_blank_address2_means_no_unit():
    assert standardize(submitted(address2="  ")).unit is None


def test_leading_zeros_survive():
    address = standardize(submitted(address2="Unit 04", postal_code="00501"))
    assert (address.unit, address.postal_code) == ("UNIT 04", "00501")


# -- addresses that must stay apart -----------------------------------------


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"address2": "Apt 4B"}, {"address2": "Apt 4C"}),
        ({"address2": "Apt 4B"}, {"address2": None}),
        ({"address2": "Apt 4B"}, {"address2": "Unit 4B"}),
        ({"address2": "Unit 4"}, {"address2": "Unit 04"}),
        ({"address1": "123 Example St"}, {"address1": "124 Example St"}),
        ({"address1": "12-34 Example St"}, {"address1": "1234 Example St"}),
        ({"address1": "123 1/2 Example St"}, {"address1": "123 Example St"}),
        ({"address1": "123A Example St"}, {"address1": "123 Example St"}),
        ({"address1": "123 N Example St"}, {"address1": "123 S Example St"}),
        ({"address1": "123 N Example St"}, {"address1": "123 Example St"}),
        ({"address1": "123 N Example St"}, {"address1": "123 Example St N"}),
        ({"address1": "123 North St"}, {"address1": "123 N St"}),
        ({"address1": "123 Example St"}, {"address1": "123 Example Ave"}),
        ({"address1": "123 Smith-Jones Rd"}, {"address1": "123 Smith Jones Rd"}),
        ({"state": "FL"}, {"state": "GA"}),
        ({"city": "Example City"}, {"city": "Other City"}),
        ({"postal_code": "32601-1234"}, {"postal_code": "32601-9999"}),
        ({"postal_code": "32601-1234"}, {"postal_code": "32601"}),
    ],
)
def test_distinct_addresses_have_distinct_identities(left, right):
    assert identity_of(**left) != identity_of(**right)


# -- input that must be refused ---------------------------------------------


@pytest.mark.parametrize(("field", "refused", "plain"), LOOKALIKE_SPELLINGS)
def test_lookalike_is_refused_and_its_plain_spelling_accepted(field, refused, plain):
    standardize(submitted(**lookalike_address(field, plain)))
    with pytest.raises(InvalidAddressError) as caught:
        standardize(submitted(**lookalike_address(field, refused)))
    assert caught.value.field == field
    assert refused not in str(caught.value)


@pytest.mark.parametrize("mark", ["'", "`", "´", "‘", "’", "ʼ", "′", "＇"])
@pytest.mark.parametrize(
    ("field", "template"),
    [
        ("address1", "123 O{}Brien St"),
        ("address1", "123 {}Example St"),
        ("address1", "123 Example{} St"),
        ("address2", "Apt 4{}B"),
        ("city", "Example{}s City"),
    ],
)
def test_every_apostrophe_style_is_refused(field, template, mark):
    with pytest.raises(InvalidAddressError):
        standardize(submitted(**{field: template.format(mark)}))


def test_compatibility_letter_is_refused():
    # NFD turns the Kelvin sign into an ordinary K without any combining mark.
    with pytest.raises(InvalidAddressError):
        standardize(submitted(address2="Apt \u212a1"))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("country", "CA"),
        ("country", " "),
        ("state", "PR"),  # a territory
        ("state", "AE"),  # military mail
        ("state", "ZZ"),
        ("postal_code", "3260"),
        ("postal_code", "326011234"),
        ("postal_code", "32601-12"),
        ("postal_code", "٣٢٦٠١"),  # Arabic-Indic digits
        ("address1", ""),
        ("address1", "---"),
        ("address1", "..."),
        ("address1", "Example Street"),  # no house number
        ("address1", "123"),  # no street name
        ("address1", "123 #"),
        ("address1", "123 Lot"),
        ("address1", "PO Box 12"),
        ("address1", "123 Example St & 5th Ave"),
        ("address1", "123 Example St (rear)"),  # library would invent "UNIT REAR"
        ("address1", "123½ Example St"),  # NFKC would read 1231/2
        ("address1", "1,234 Example St"),
        ("address1", "123 5 Ave"),  # library would invent "5TH"
        ("address1", "123 Example St Example City"),  # library drops the city
        ("address1", "123 Ехample St"),  # Cyrillic look-alikes
        ("address1", "123 Example St\x00"),
        ("address1", "123 Example\u200b St"),  # zero-width space
        ("address1", "\ud800 123 Example St"),  # lone surrogate
        ("address2", "4B"),  # library would invent "UNIT 4B"
        ("address2", "N"),  # would become a street direction
        ("address2", "Apt A'B"),  # must not become AB
        ("address2", "Apt #"),
        ("address2", "???"),
        ("city", "City 9"),
        ("city", "!!!"),
        *((name, "1" * (limit + 1)) for name, limit in MAX_LENGTHS.items()),
    ],
)
def test_unsafe_or_unsupported_input_is_refused(field, value):
    with pytest.raises(InvalidAddressError) as caught:
        standardize(submitted(**{field: value}))
    if value.strip():
        assert value not in str(caught.value)  # messages never quote the input
