"""The Location domain model: plain Python values with no AWS or HTTP in sight.

Two kinds of object live here, and the difference matters:

* *Value objects* (``SubmittedAddress``, ``StandardizedAddress``,
  ``CanonicalIdentity``) are defined entirely by their contents. Two of them
  with equal fields are interchangeable.
* ``Location`` is an *entity*. It is defined by its ID, so two ``Location``
  objects are equal when their IDs are equal, whatever else they carry.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

IDENTITY_VERSION = "v1"

SUPPORTED_COUNTRY = "US"

# The 50 states plus the District of Columbia. A frozenset gives constant-time
# membership tests and cannot be modified by an importing module.
SUPPORTED_STATES = frozenset(
    """
    AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS
    MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI
    WY
    """.split()
)

DIRECTIONS = frozenset({"N", "S", "E", "W", "NE", "NW", "SE", "SW"})

# [0-9] rather than \d: \d also matches digits from other scripts.
POSTAL_CODE_PATTERN = re.compile(r"[0-9]{5}(?:-[0-9]{4})?")
_FRACTION_PATTERN = re.compile(r"[0-9]+/[0-9]+")


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmittedAddress:
    """A submission in V1 form, before any normalization.

    From a V1 request these are the caller's exact values. From a V2 request
    they are derived: ``address_v2.to_v1`` turns US-FL into FL, for example.
    """

    address1: str
    address2: str | None = None
    city: str
    state: str
    postal_code: str
    country: str


@dataclass(frozen=True, slots=True, kw_only=True)
class StandardizedAddress:
    """An address after normalization; the only input to identity.

    ``__post_init__`` enforces the invariants, so an instance that exists is
    valid no matter whether it came from a request or from the database.
    """

    street: str
    unit: str | None = None
    city: str
    state: str
    postal_code: str
    country: str = SUPPORTED_COUNTRY

    def __post_init__(self) -> None:
        for name in ("street", "city"):
            if not getattr(self, name):
                raise ValueError(f"{name} must not be empty")
        if self.unit == "":
            raise ValueError("a missing unit is None, not an empty string")
        if self.state not in SUPPORTED_STATES:
            raise ValueError("state is not supported")
        if not POSTAL_CODE_PATTERN.fullmatch(self.postal_code):
            raise ValueError("postal_code must be ZIP5 or ZIP+4")
        if self.country != SUPPORTED_COUNTRY:
            raise ValueError("country is not supported")

    @property
    def zip5(self) -> str:
        """The first five digits, used only to find candidates."""
        return self.postal_code[:5]

    @property
    def plus4(self) -> str | None:
        """The ZIP+4 add-on, or None when the caller did not supply one."""
        return self.postal_code[6:] or None

    @property
    def house_number(self) -> str:
        """The leading number, keeping suffixes, ranges and fractions intact."""
        number, *rest = self.street.split()
        if rest and _FRACTION_PATTERN.fullmatch(rest[0]):
            return f"{number} {rest[0]}"
        return number

    @property
    def directions(self) -> tuple[str, ...]:
        """Directional words in the street line, in the order they appear."""
        return tuple(word for word in self.street.split() if word in DIRECTIONS)


@dataclass(frozen=True, slots=True, kw_only=True)
class CanonicalIdentity:
    """The versioned text that defines "same address", plus its fingerprint.

    The canonical text is kept next to the digest so that a reader can check
    the text itself. A matching digest alone is evidence, not proof.
    """

    version: str
    canonical: str
    digest: str

    @classmethod
    def of(cls, address: StandardizedAddress) -> Self:
        """Derive the identity of a standardized address."""
        # A JSON array fixes the field order and escapes delimiters, so
        # ("AB", "C") can never collide with ("A", "BC"). A missing unit still
        # occupies its slot, as an empty string.
        components = (
            IDENTITY_VERSION,
            address.country,
            address.state,
            address.postal_code,
            address.city,
            address.street,
            address.unit or "",
        )
        canonical = json.dumps(components, ensure_ascii=True, separators=(",", ":"))
        # Built-in hash() is salted per process for strings. SHA-256 over
        # explicit UTF-8 bytes gives the same answer on every machine.
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return cls(version=IDENTITY_VERSION, canonical=canonical, digest=digest)


@dataclass(frozen=True, slots=True, kw_only=True)
class Location:
    """A stored location: an opaque ID, its address, and where it came from.

    ``compare=False`` removes a field from the generated ``__eq__`` and
    ``__hash__``, which is how a dataclass says "identity is the ID alone".
    Tests that care about contents must therefore compare fields explicitly.
    """

    location_id: str
    address: StandardizedAddress = field(compare=False)
    first_submission: SubmittedAddress = field(compare=False)
    normalization_version: str = field(compare=False)
    created_at: datetime = field(compare=False)

    def __post_init__(self) -> None:
        if not self.location_id:
            raise ValueError("location_id must not be empty")
        if self.created_at.tzinfo is None:
            raise ValueError("created_at must be timezone-aware")

    @property
    def identity(self) -> CanonicalIdentity:
        """Derived from the address, so the two can never disagree."""
        return CanonicalIdentity.of(self.address)
