"""The V2 submission: room for any address, and a strict bridge to V1.

V2 can *represent* an address anywhere. It can *resolve* only the US addresses
that V1 supports. ``to_v1`` either carries the whole address across or refuses.
It never fills in a country, joins lines or drops text, and it leaves all real
checking to ``normalization.standardize``.
"""

import re
from dataclasses import dataclass

from errors import InsufficientAddressError, UnsupportedAddressError
from location_model import SUPPORTED_COUNTRY, SubmittedAddress

MAX_RESOLVABLE_LINES = 2

# V1 reports problems under its own field names. V2 callers never sent those.
V2_FIELD_NAMES = {
    "address": "address_lines",
    "address1": "address_lines",
    "address2": "address_lines",
    "state": "territory",
    "country": "country_code",
}

# ISO 3166-2 writes Florida as US-FL. The letters are listed instead of using
# re.IGNORECASE, which would let other scripts' letters match, such as U+017F.
_US_SUBDIVISION = re.compile(r"[Uu][Ss]-([A-Za-z]{2})")


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmittedAddressV2:
    """What a V2 caller sent, unchanged. None means "not supplied".

    The last three fields say how an outside system refers to the place. They
    are that system's claim, not our identity: the qualifier DE can mean a
    destination, and the identifier 0042 means nothing without its source.
    """

    address_lines: tuple[str, ...] = ()
    city: str | None = None
    territory: str | None = None
    postal_code: str | None = None
    country_code: str | None = None
    location_qualifier: str | None = None
    location_identifier: str | None = None
    source_context: str | None = None


def to_v1(submitted: SubmittedAddressV2) -> SubmittedAddress:
    """Express a V2 address as V1, or raise. External references are left out."""
    country = submitted.country_code
    if country is None or _is_blank(country):
        raise InsufficientAddressError(
            "country_code", "is required; a country is never assumed"
        )
    if country.upper() != SUPPORTED_COUNTRY:
        raise UnsupportedAddressError(
            "country_code", "only country US can be resolved"
        )

    # A blank line says nothing, so skipping it loses nothing.
    lines = [line for line in submitted.address_lines if not _is_blank(line)]
    city, territory, postal_code = (
        value or ""
        for value in (submitted.city, submitted.territory, submitted.postal_code)
    )
    missing = [
        name
        for name, absent in (
            ("address_lines", not lines),
            ("city", _is_blank(city)),
            ("territory", _is_blank(territory)),
            ("postal_code", _is_blank(postal_code)),
        )
        if absent
    ]
    if missing:
        raise InsufficientAddressError(missing[0], f"missing: {', '.join(missing)}")
    if len(lines) > MAX_RESOLVABLE_LINES:
        raise UnsupportedAddressError(
            "address_lines",
            f"at most {MAX_RESOLVABLE_LINES} lines that are not blank can be resolved",
        )

    subdivision = _US_SUBDIVISION.fullmatch(territory)
    return SubmittedAddress(
        address1=lines[0],
        address2=lines[1] if len(lines) > 1 else None,
        city=city,
        state=subdivision[1] if subdivision else territory,
        postal_code=postal_code,
        country=country,
    )


def _is_blank(text: str) -> bool:
    # Spaces only. Tabs and other control characters go on to be refused.
    return not text.strip(" ")
