"""Test doubles and builders. Nothing here ships in the Lambda package."""

import threading
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any

from botocore.exceptions import ClientError

from location_model import CanonicalIdentity, Location, SubmittedAddress
from matching import CandidateRecord
from resolver import CandidatePage, Claim, TimeLeft

TABLE_NAME = "laas-test"
INDEX_NAME = "GSI1"

# The same keys, index and projection as app.py. scripts/local_http.py uses it too.
TABLE_SCHEMA: dict[str, Any] = {
    "BillingMode": "PAY_PER_REQUEST",
    "AttributeDefinitions": [
        {"AttributeName": name, "AttributeType": "S"}
        for name in ("PK", "SK", "GSI1PK", "GSI1SK")
    ],
    "KeySchema": [
        {"AttributeName": "PK", "KeyType": "HASH"},
        {"AttributeName": "SK", "KeyType": "RANGE"},
    ],
    "GlobalSecondaryIndexes": [
        {
            "IndexName": INDEX_NAME,
            "KeySchema": [
                {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
            ],
            "Projection": {
                "ProjectionType": "INCLUDE",
                "NonKeyAttributes": ["location_id", "standardized_address"],
            },
        }
    ],
}

# (field, spelling that must be refused, the plain ASCII spelling it must never
# be mistaken for). Escapes are used because "\u00f1" and "n\u0303" look the same
# on screen. The first is one composed character, the second is a letter
# followed by a combining mark.
LOOKALIKE_SPELLINGS = [
    # units on their own line
    ("address2", "Apt 4\u1e02", "Apt 4B"),
    ("address2", "Apt 4B\u0307", "Apt 4B"),
    ("address2", "Apt \u00d11", "Apt N1"),
    ("address2", "Apt N\u03031", "Apt N1"),
    ("address2", "Apt A'B", "Apt AB"),
    ("address2", "Apt A\u2019B", "Apt AB"),
    # units written inside address1
    ("address1", "123 Example St Apt 4\u1e02", "123 Example St Apt 4B"),
    ("address1", "123 Example St Apt 4B\u0307", "123 Example St Apt 4B"),
    ("address1", "123 Example St Apt \u00d11", "123 Example St Apt N1"),
    ("address1", "123 Example St Apt N\u03031", "123 Example St Apt N1"),
    ("address1", "123 Example St Apt A'B", "123 Example St Apt AB"),
    ("address1", "123 Example St Apt A\u2019B", "123 Example St Apt AB"),
    # street names
    ("address1", "123 Pe\u00f1a St", "123 Pena St"),
    ("address1", "123 Pen\u0303a St", "123 Pena St"),
    ("address1", "123 O'Brien St", "123 OBrien St"),
    ("address1", "123 O\u2019Brien St", "123 OBrien St"),
    # cities
    ("city", "Pe\u00f1asco", "Penasco"),
    ("city", "Pen\u0303asco", "Penasco"),
    ("city", "Coeur d'Alene", "Coeur dAlene"),
    ("city", "Coeur d\u2019Alene", "Coeur dAlene"),
    # codes, which must not become valid by losing an accent
    ("state", "F\u013d", "FL"),
    ("country", "\u00daS", "US"),
]


def lookalike_address(field: str, value: str) -> dict[str, str]:
    """Changes to a valid address; a unit inside address1 replaces address2."""
    return {field: value} | ({"address2": ""} if field == "address1" else {})


def submitted(**changes: Any) -> SubmittedAddress:
    """A valid synthetic address, with any fields overridden."""
    fields = {
        "address1": "123 Example Street",
        "address2": "Apt 4B",
        "city": "Example City",
        "state": "FL",
        "postal_code": "32601",
        "country": "US",
    }
    return SubmittedAddress(**(fields | changes))


def client_error(code: str, operation: str, reasons: list[str] | None = None) -> ClientError:
    """An SDK error shaped like the real one, including cancellation reasons."""
    response: dict[str, Any] = {"Error": {"Code": code, "Message": "synthetic"}}
    if reasons is not None:
        response["CancellationReasons"] = [{"Code": reason} for reason in reasons]
    return ClientError(response, operation)


def canceled(*reasons: str) -> ClientError:
    return client_error(
        "TransactionCanceledException", "TransactWriteItems", list(reasons)
    )


class SpyClient:
    """Wraps an SDK client: records each call and can inject events before it.

    ``before["get_item"] = [None, error]`` lets the first get_item through and
    makes the second one raise. A callable is run, and then the call proceeds,
    which is how a test makes a rival win a race at an exact moment.
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.before: dict[str, list[Exception | Callable[[], None] | None]] = {}

    def __getattr__(self, operation: str) -> Callable[..., Any]:
        def call(**request: Any) -> Any:
            self.calls.append((operation, request))
            queue = self.before.get(operation)
            event = queue.pop(0) if queue else None
            if isinstance(event, Exception):
                raise event
            if event is not None:
                event()
            return getattr(self._client, operation)(**request)

        return call

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(operation for operation, _ in self.calls))

    def requests(self, operation: str) -> list[dict[str, Any]]:
        return [request for name, request in self.calls if name == operation]


class InMemoryLocationRepository:
    """Satisfies the LocationRepository protocol without inheriting from it.

    The lock stands in for DynamoDB's atomic conditional write. It works only
    because all threads share this one object; Lambda instances share nothing.
    """

    def __init__(self) -> None:
        self.by_digest: dict[str, Location] = {}
        self.pages: list[CandidatePage | Exception] = []
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def find_exact(self, identity: CanonicalIdentity) -> Location | None:
        self.calls.append("find_exact")
        return self.by_digest.get(identity.digest)

    def claim(self, location: Location, *, time_left: TimeLeft) -> Claim:
        self.calls.append("claim")
        with self._lock:
            winner = self.by_digest.setdefault(location.identity.digest, location)
        return Claim(location=winner, created=winner is location, attempts=1)

    def iter_candidate_pages(
        self, zip5: str, *, page_size: int
    ) -> Iterator[CandidatePage]:
        for page in self.pages or [CandidatePage(records=(), has_more=False)]:
            self.calls.append("query_page")
            if isinstance(page, Exception):
                raise page
            yield page


def record(location_id: str, **changes: Any) -> CandidateRecord:
    from normalization import standardize

    return CandidateRecord(
        location_id=location_id, address=standardize(submitted(**changes))
    )
