"""DynamoDB storage for locations: the only module that knows about items.

Each location is two items, written together or not at all:

    PK = LOC_HASH#v1#<sha256>   SK = UNIQUE     claims the canonical identity
    PK = LOC#<location_id>      SK = METADATA   holds the location itself

The first item is the uniqueness guarantee. DynamoDB enforces uniqueness only
on primary keys, so the thing that must be unique has to *be* a primary key.
"""

import random
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum, auto
from typing import Any

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError

from errors import (
    DependencyError,
    DependencyUnavailableError,
    IntegrityError,
    LocationIdCollisionError,
)
from location_model import (
    CanonicalIdentity,
    Location,
    StandardizedAddress,
    SubmittedAddress,
)
from matching import CandidateRecord
from resolver import CandidatePage, Claim, TimeLeft, unlimited_time

LOCK_SORT_KEY = "UNIQUE"
LOCATION_SORT_KEY = "METADATA"

MAX_WRITE_ATTEMPTS = 3
RETRY_RESERVE_SECONDS = 3.0

_CONDITION_FAILED = "ConditionalCheckFailed"
_CANCELED = "TransactionCanceledException"

# Codes for a request that failed as a whole.
_RETRYABLE_ERRORS = frozenset(
    {
        "InternalServerError",
        "ProvisionedThroughputExceededException",
        "RequestLimitExceeded",
        "ServiceUnavailable",
        "ThrottlingException",
        "TransactionInProgressException",
    }
)
# Codes for one item inside a canceled transaction. "None" marks an item that
# was fine itself but was canceled along with the others.
_RETRYABLE_REASONS = frozenset(
    {
        _CONDITION_FAILED,
        "None",
        "ProvisionedThroughputExceeded",
        "ThrottlingError",
        "TransactionConflict",
    }
)

Item = dict[str, Any]


class DynamoLocationRepository:
    """Implements ``resolver.LocationRepository`` with a low-level client."""

    def __init__(
        self,
        client: Any,
        *,
        table_name: str,
        index_name: str,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._table_name = table_name
        self._index_name = index_name
        self._sleep = sleep

    # -- exact lookup ------------------------------------------------------

    def find_exact(self, identity: CanonicalIdentity) -> Location | None:
        """Follow the lock to its location, checking that the two agree.

        Two strongly consistent reads. The lock could carry a copy of the
        address and save one, but then there would be two versions of the truth.
        """
        lock = self._get_item(lock_key(identity))
        if lock is None:
            return None
        if (lock.get("canonical"), lock.get("identity_version")) != (
            identity.canonical,
            identity.version,
        ):
            raise IntegrityError("lock does not match the identity it is filed under")

        location_id = lock.get("location_id")
        if not isinstance(location_id, str) or not location_id:
            raise IntegrityError("lock does not name a location")
        item = self._get_item(location_key(location_id))
        if item is None:
            raise IntegrityError("lock points to a location that does not exist")
        location = location_from_item(item)
        if location.location_id != location_id or location.identity != identity:
            raise IntegrityError("lock and location disagree")
        return location

    def _get_item(self, key: Item) -> Item | None:
        response = self._read(
            "GetItem",
            self._client.get_item,
            TableName=self._table_name,
            Key=serialize(key),
            ConsistentRead=True,
        )
        # DynamoDB reports "not found" by leaving Item out of the response.
        item = response.get("Item")
        return deserialize(item) if item else None

    # -- minting -----------------------------------------------------------

    def claim(
        self, location: Location, *, time_left: TimeLeft = unlimited_time
    ) -> Claim:
        """Insert lock and location atomically, or return the earlier winner.

        A failed write is never assumed to be a lost race. The lock is read
        again, and only a complete, matching record counts as a winner.
        """
        request = self._mint_request(location)
        for attempt in range(1, MAX_WRITE_ATTEMPTS + 1):
            try:
                self._client.transact_write_items(**request)
            except (ClientError, BotoCoreError) as error:
                failure = classify_write_failure(error)
            else:
                return Claim(location=location, created=True, attempts=attempt)

            if failure.kind is FailureKind.REJECTED:
                raise DependencyError("TransactWriteItems", failure.code, attempt)

            winner = self.find_exact(location.identity)
            if winner is not None:
                # After a timeout the "winner" can be our own write, whose
                # reply was lost. Matching IDs reveal that.
                created = winner.location_id == location.location_id
                return Claim(location=winner, created=created, attempts=attempt)

            if failure.kind is FailureKind.ID_COLLISION:
                raise LocationIdCollisionError("location ID is already in use")
            if failure.kind is FailureKind.CANCELED:
                raise DependencyError("TransactWriteItems", failure.code, attempt)
            if attempt == MAX_WRITE_ATTEMPTS or time_left() < RETRY_RESERVE_SECONDS:
                break
            self._sleep(backoff_seconds(attempt))
        raise DependencyUnavailableError("TransactWriteItems", failure.code, attempt)

    def _mint_request(self, location: Location) -> dict[str, Any]:
        def insert_only(item: Item) -> dict[str, Any]:
            # The condition is evaluated against the item with this exact PK
            # and SK, so it means "no such item yet".
            return {
                "Put": {
                    "TableName": self._table_name,
                    "Item": serialize(item),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            }

        return {
            # classify_write_failure relies on this order: lock, then location.
            "TransactItems": [
                insert_only(lock_to_item(location)),
                insert_only(location_to_item(location)),
            ],
            # Makes a resend of this same write safe after a lost reply.
            "ClientRequestToken": location.location_id,
        }

    # -- candidate discovery -----------------------------------------------

    def iter_candidate_pages(
        self, zip5: str, *, page_size: int
    ) -> Iterator[CandidatePage]:
        """Yield the ZIP partition page by page; each step sends one Query.

        Index reads are eventually consistent, and DynamoDB offers no
        alternative. A location minted a moment ago may be missing.
        """
        request: dict[str, Any] = {
            "TableName": self._table_name,
            "IndexName": self._index_name,
            "KeyConditionExpression": "GSI1PK = :zip",
            "ExpressionAttributeValues": serialize({":zip": zip_partition(zip5)}),
            "Limit": page_size,
        }
        while True:
            response = self._read("Query", self._client.query, **request)
            last_key = response.get("LastEvaluatedKey")
            yield CandidatePage(
                records=tuple(
                    candidate_from_item(deserialize(item)) for item in response["Items"]
                ),
                has_more=bool(last_key),
            )
            if not last_key:
                return
            request["ExclusiveStartKey"] = last_key

    # -- shared read path --------------------------------------------------

    def _read(
        self, operation: str, call: Callable[..., dict[str, Any]], **request: Any
    ) -> dict[str, Any]:
        """Run a read, translating SDK errors. botocore already retried it."""
        try:
            return call(**request)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code in _RETRYABLE_ERRORS:
                raise DependencyUnavailableError(operation, code) from error
            raise DependencyError(operation, code) from error
        except BotoCoreError as error:  # timeouts, connection failures
            raise DependencyUnavailableError(operation, type(error).__name__) from error


# -- write failures ---------------------------------------------------------


class FailureKind(Enum):
    RETRYABLE = auto()  # may succeed if sent again
    ID_COLLISION = auto()  # another location already has this ID
    CANCELED = auto()  # canceled for a reason that a retry will not fix
    REJECTED = auto()  # never started, e.g. access denied


@dataclass(frozen=True, slots=True)
class WriteFailure:
    kind: FailureKind
    code: str


def classify_write_failure(error: ClientError | BotoCoreError) -> WriteFailure:
    """Decide what a failed mint means, using only structured error data."""
    if not isinstance(error, ClientError):
        # No reply arrived, so the write may or may not have been committed.
        return WriteFailure(FailureKind.RETRYABLE, type(error).__name__)

    code = error.response["Error"]["Code"]
    if code != _CANCELED:
        kind = (
            FailureKind.RETRYABLE if code in _RETRYABLE_ERRORS else FailureKind.REJECTED
        )
        return WriteFailure(kind, code)

    reasons = [
        reason.get("Code", "None")
        for reason in error.response.get("CancellationReasons", [])
    ]
    label = f"{code}[{','.join(reasons)}]"
    if reasons == ["None", _CONDITION_FAILED]:
        return WriteFailure(FailureKind.ID_COLLISION, label)
    if reasons and _RETRYABLE_REASONS.issuperset(reasons):
        return WriteFailure(FailureKind.RETRYABLE, label)
    return WriteFailure(FailureKind.CANCELED, label)


def backoff_seconds(attempt: int) -> float:
    """Exponential backoff with full jitter: up to 0.1 s, 0.2 s, 0.4 s..."""
    return random.uniform(0, 0.05 * 2**attempt)


# -- keys and item mapping --------------------------------------------------


def lock_key(identity: CanonicalIdentity) -> Item:
    return {
        "PK": f"LOC_HASH#{identity.version}#{identity.digest}",
        "SK": LOCK_SORT_KEY,
    }


def location_key(location_id: str) -> Item:
    return {"PK": f"LOC#{location_id}", "SK": LOCATION_SORT_KEY}


def zip_partition(zip5: str) -> str:
    return f"ZIP#{zip5}"


def lock_to_item(location: Location) -> Item:
    """The uniqueness claim. It has no GSI1 keys, so GSI1 never contains it."""
    identity = location.identity
    return {
        **lock_key(identity),
        "entity_type": "LOCATION_LOCK",
        "location_id": location.location_id,
        "canonical": identity.canonical,
        "identity_version": identity.version,
    }


def location_to_item(location: Location) -> Item:
    identity = location.identity
    return {
        **location_key(location.location_id),
        "GSI1PK": zip_partition(location.address.zip5),
        "GSI1SK": f"LOC#{location.location_id}",
        "entity_type": "LOCATION",
        "location_id": location.location_id,
        "standardized_address": asdict(location.address),
        "first_submission": asdict(location.first_submission),
        "zip5": location.address.zip5,
        "canonical": identity.canonical,
        "identity_version": identity.version,
        "normalization_version": location.normalization_version,
        "created_at": location.created_at.isoformat(),
    }


def location_from_item(item: Mapping[str, Any]) -> Location:
    """Rebuild the entity and check it against the identity stored with it."""
    try:
        location = Location(
            location_id=item["location_id"],
            address=StandardizedAddress(**item["standardized_address"]),
            first_submission=SubmittedAddress(**item["first_submission"]),
            normalization_version=item["normalization_version"],
            created_at=datetime.fromisoformat(item["created_at"]),
        )
        stored = (item["canonical"], item["identity_version"])
    except (KeyError, TypeError, ValueError):
        raise IntegrityError("stored location is malformed") from None
    if stored != (location.identity.canonical, location.identity.version):
        raise IntegrityError("stored location does not match its canonical identity")
    return location


def candidate_from_item(item: Mapping[str, Any]) -> CandidateRecord:
    try:
        return CandidateRecord(
            location_id=item["location_id"],
            address=StandardizedAddress(**item["standardized_address"]),
        )
    except (KeyError, TypeError, ValueError):
        raise IntegrityError("indexed location is malformed") from None


_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


def serialize(values: Mapping[str, Any]) -> Item:
    """Python values to DynamoDB's typed form: "x" -> {"S": "x"}.

    TypeSerializer raises TypeError for floats, so none can slip through.
    """
    return {name: _serializer.serialize(value) for name, value in values.items()}


def deserialize(values: Mapping[str, Any]) -> Item:
    return {name: _deserializer.deserialize(value) for name, value in values.items()}
