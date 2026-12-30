"""Turn a submitted address into a standardized one, or refuse to.

``usaddress-scourgify`` does the parsing and abbreviating, but its parser is a
statistical model and its cleanup can drop or invent text. For example, it
turns a bare ``4B`` into ``UNIT 4B``. An identity must not rest on a guess, so
this module wraps it with two checks of our own:

1. *Before*: clean the text into known ASCII tokens, rejecting anything whose
   meaning is unclear.
2. *After*: account for every token. The output must contain the same tokens in
   the same order, each unchanged or replaced by its published abbreviation.

The result is deliberately conservative. Some equivalent spellings stay
distinct; different addresses should not be merged silently.
"""

import re
import unicodedata

from scourgify import normalize_address_record
from scourgify.address_constants import (
    DIRECTIONAL_REPLACEMENTS,
    OCCUPANCY_TYPE_ABBREVIATIONS,
    STREET_TYPE_ABBREVIATIONS,
)
from scourgify.exceptions import AddressNormalizationError

from errors import InvalidAddressError
from location_model import (
    POSTAL_CODE_PATTERN,
    SUPPORTED_COUNTRY,
    SUPPORTED_STATES,
    StandardizedAddress,
    SubmittedAddress,
)

# Any change to these library versions, or to the rules below, can change
# canonical text. That requires a new IDENTITY_VERSION, not an edit to "v1".
# guard-2 kept v1 because nothing was ever deployed, and because it only refuses
# more input: every address it still accepts has the same canonical text.
NORMALIZATION_VERSION = "guard-2/scourgify-0.7.1/usaddress-0.5.16"

MAX_LENGTHS = {
    "address1": 100,
    "address2": 60,
    "city": 50,
    "state": 2,
    "postal_code": 10,
    "country": 2,
}

_LINE_ABBREVIATIONS = {**STREET_TYPE_ABBREVIATIONS, **DIRECTIONAL_REPLACEMENTS}
_UNIT_DESIGNATORS = frozenset(OCCUPANCY_TYPE_ABBREVIATIONS) | frozenset(
    OCCUPANCY_TYPE_ABBREVIATIONS.values()
)

_INITIALISM = re.compile(r"(?:[A-Z]\.){2,}")  # N.E. or P.O.
# Letters and digits, optionally joined by a single hyphen, slash or decimal
# point. The hyphen in 12-34 is significant and survives.
_STREET_TOKEN = re.compile(r"[A-Z0-9]+(?:[-/][A-Z0-9]+|(?<=[0-9])\.[0-9]+)*")
_CITY_TOKEN = re.compile(r"[A-Z]+(?:-[A-Z]+)*")

_UNSAFE = "contains characters or punctuation that cannot be interpreted safely"


def standardize(submitted: SubmittedAddress) -> StandardizedAddress:
    """Validate and normalize an address, raising InvalidAddressError if unsafe."""
    _check_lengths(submitted)
    country = _to_ascii_upper(submitted.country, "country")
    if country != SUPPORTED_COUNTRY:
        raise InvalidAddressError("country", "only country US is supported")
    state = _to_ascii_upper(submitted.state, "state")
    if state not in SUPPORTED_STATES:
        raise InvalidAddressError(
            "state", "must be the two-letter code of a US state or DC"
        )
    postal_code = submitted.postal_code.strip()
    if not POSTAL_CODE_PATTERN.fullmatch(postal_code):
        raise InvalidAddressError("postal_code", "must look like 12345 or 12345-6789")

    city = " ".join(_city_tokens(submitted.city))
    street, unit = _standardize_lines(submitted, city, state, postal_code)
    return StandardizedAddress(
        street=street,
        unit=unit,
        city=city,
        state=state,
        postal_code=postal_code,
        country=country,
    )


def _check_lengths(submitted: SubmittedAddress) -> None:
    for name, limit in MAX_LENGTHS.items():
        value = getattr(submitted, name)
        if value is None:
            continue
        if len(value) > limit:
            raise InvalidAddressError(name, f"must be at most {limit} characters")
        if not value.strip() and name != "address2":
            raise InvalidAddressError(name, "must not be blank")


def _to_ascii_upper(text: str, field: str) -> str:
    """Uppercase and tidy spacing, refusing accents instead of removing them.

    Dropping the mark from "4Ḃ" would leave "4B", another apartment, and no
    later step could tell. This must therefore see the original characters:
    no Unicode normalization first, and no upper(), which turns "ß" into "SS".
    """
    if any(unicodedata.category(char).startswith("C") for char in text):
        raise InvalidAddressError(field, "contains control characters")
    text = " ".join(text.split())  # also turns a no-break space into a space
    if not text.isascii():
        raise InvalidAddressError(field, _UNSAFE)
    return text.upper()


def _clean_word(word: str) -> str:
    """Drop periods that carry no meaning: ST. -> ST, N.E. -> NE.

    Apostrophes stay, and no token pattern allows one, so O'BRIEN is refused.
    """
    word = _INITIALISM.sub(lambda match: match[0].replace(".", ""), word)
    return word.removesuffix(".")


def _city_tokens(city: str) -> list[str]:
    tokens = [_clean_word(word) for word in _to_ascii_upper(city, "city").split()]
    if not all(_CITY_TOKEN.fullmatch(token) for token in tokens):
        raise InvalidAddressError("city", _UNSAFE)
    return tokens


def _street_tokens(text: str, field: str) -> list[tuple[str, str]]:
    """Split a line into (written, cleaned) pairs, rejecting unclear tokens."""
    # A comma is a separator only when a space or the end follows it, so
    # "1,234" stays intact here and is rejected below.
    spaced = re.sub(r",(?= |$)", " ", _to_ascii_upper(text, field)).replace("#", " # ")
    if spaced.rstrip().endswith("#"):
        raise InvalidAddressError(field, "has a unit marker with no unit after it")
    pairs: list[tuple[str, str]] = []
    for word in spaced.split():
        cleaned = _clean_word(word)
        if cleaned == "#":
            # "APT # 4B" and "APT 4B" say the same thing; a lone "#" is kept.
            if pairs and pairs[-1][1] in _UNIT_DESIGNATORS:
                continue
        elif not _STREET_TOKEN.fullmatch(cleaned):
            raise InvalidAddressError(field, _UNSAFE)
        pairs.append((word, cleaned))
    return pairs


def _standardize_lines(
    submitted: SubmittedAddress, city: str, state: str, postal_code: str
) -> tuple[str, str | None]:
    line1 = _street_tokens(submitted.address1, "address1")
    line2 = _street_tokens(submitted.address2 or "", "address2")
    if not line1 or not any(char.isdigit() for char in line1[0][1]):
        raise InvalidAddressError("address1", "must begin with a house number")

    try:
        record = normalize_address_record(
            {
                "address_line_1": " ".join(cleaned for _, cleaned in line1),
                "address_line_2": " ".join(cleaned for _, cleaned in line2) or None,
                "city": city,
                "state": state,
                "postal_code": postal_code,
            }
        )
    except AddressNormalizationError:
        # "from None" because the library's message quotes the whole address.
        raise InvalidAddressError(
            "address1", "could not be parsed as an unambiguous US street address"
        ) from None

    street = record["address_line_1"] or ""
    unit = record["address_line_2"]
    _verify_nothing_lost(line1, line2, street, unit or "")
    context = (record["city"], record["state"], record["postal_code"])
    if context != (city, state, postal_code):
        raise InvalidAddressError("address1", "conflicts with city, state or ZIP")
    return street, unit


def _verify_nothing_lost(
    line1: list[tuple[str, str]],
    line2: list[tuple[str, str]],
    street: str,
    unit: str,
) -> None:
    """Prove the library's output is a faithful rewrite of our input tokens."""
    submitted = line1 + line2
    street_out, unit_out = street.split(), unit.split()
    if len(submitted) != len(street_out) + len(unit_out):
        raise InvalidAddressError(
            "address",  # either line may be the cause
            "could not be standardized without adding or removing information; "
            "units need a designator such as APT, STE or UNIT",
        )
    # The unit may be written inside address1, but address2 must never leak
    # into the street line.
    if len(unit_out) < len(line2):
        raise InvalidAddressError("address2", "is not a recognizable unit")

    # "123 #" or "123 LOT" parses, but names no street.
    if "#" in street_out or not set(street_out[1:]) - _UNIT_DESIGNATORS:
        raise InvalidAddressError("address1", "must include a street name")

    street_in = submitted[: len(street_out)]
    unit_in = submitted[len(street_out) :]
    for (_, before), after in zip(street_in, street_out, strict=True):
        if after not in (before, _LINE_ABBREVIATIONS.get(before)):
            raise InvalidAddressError("address1", "could not be standardized safely")
    for (written, before), after in zip(unit_in, unit_out, strict=True):
        # Unit identifiers are short and dense, so A.B. must not become AB.
        if written.removesuffix(".") != before or after not in (
            before,
            OCCUPANCY_TYPE_ABBREVIATIONS.get(before),
        ):
            raise InvalidAddressError("address2", "could not be standardized safely")
