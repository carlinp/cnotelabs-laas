"""A separate study example: the same address as a namedtuple and a dataclass.

Run it with ``python examples/namedtuple_contrast.py`` from the project root.
Production code uses the dataclass. This file shows why.
"""

import sys
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from location_model import StandardizedAddress  # noqa: E402

AddressTuple = namedtuple("AddressTuple", "street unit city state postal_code country")

VALUES = ("123 EXAMPLE ST", "APT 4B", "EXAMPLE CITY", "FL", "32601", "US")


def main() -> None:
    as_tuple = AddressTuple(*VALUES)
    as_dataclass = StandardizedAddress(
        **dict(zip(AddressTuple._fields, VALUES, strict=True))
    )

    print("Both give named access:", as_tuple.city, "|", as_dataclass.city)

    # A namedtuple IS a tuple, so it equals any tuple with the same contents.
    print("namedtuple == plain tuple:", as_tuple == VALUES)
    print("dataclass  == plain tuple:", as_dataclass == VALUES)

    # It also has a length and an order, which mean nothing for an address.
    print("namedtuple[0]:", as_tuple[0])
    try:
        as_dataclass[0]
    except TypeError as error:
        print("dataclass[0]: TypeError:", error)

    # Nothing stops a namedtuple from holding nonsense.
    print("namedtuple accepts:", as_tuple._replace(state="ZZ").state)
    try:
        StandardizedAddress(
            street="123 EXAMPLE ST", city="EXAMPLE CITY", state="ZZ", postal_code="32601"
        )
    except ValueError as error:
        print("dataclass rejects ZZ: ValueError:", error)


if __name__ == "__main__":
    main()
