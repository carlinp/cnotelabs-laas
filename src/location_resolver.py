"""Lambda entry point: HTTP in, HTTP out, and one structured log line.

The handler parses, calls the service, and translates the outcome. It makes no
business decisions, and it is the only module that knows status codes.
"""

import base64
import binascii
import json
import logging
import os
from collections.abc import Callable
from dataclasses import asdict, fields
from functools import cache
from typing import Any

import boto3
from botocore.config import Config

from address_v2 import V2_FIELD_NAMES, SubmittedAddressV2, to_v1
from errors import (
    DependencyError,
    DependencyUnavailableError,
    IntegrityError,
    InvalidAddressError,
    LocationServiceError,
    MalformedRequestError,
)
from location_model import IDENTITY_VERSION, SubmittedAddress
from repository import DynamoLocationRepository
from resolver import (
    CandidateDiscovery,
    LocationResolver,
    Resolution,
    ResolutionStatus,
    TimeLeft,
)

MAX_BODY_BYTES = 4096

# Every other route is V1, as before V2 existed.
V2_ROUTE_KEY = "POST /v2/locations/resolve"

_REQUIRED_FIELDS = frozenset({"address1", "city", "state", "postal_code", "country"})
_OPTIONAL_FIELDS = frozenset({"address2"})
_V2_FIELDS = frozenset(field.name for field in fields(SubmittedAddressV2))

_STATUS_CODES = {
    ResolutionStatus.MINTED_NEW: 201,
    ResolutionStatus.EXISTING_EXACT: 200,
}

logger = logging.getLogger("location_resolver")
logger.setLevel(logging.INFO)

Response = dict[str, Any]


def lambda_handler(event: dict[str, Any], context: Any) -> Response:
    """The function AWS Lambda calls."""
    return handle(
        event,
        resolver_provider=get_resolver,
        time_left=lambda: context.get_remaining_time_in_millis() / 1000,
        request_id=context.aws_request_id,
    )


@cache
def get_resolver() -> LocationResolver:
    """Build the service once per execution environment.

    ``cache`` keeps the SDK client, with its open connections, for later
    invocations of a warm Lambda. It holds no addresses: another Lambda
    instance could not see them, so only the table can guarantee uniqueness.
    """
    client = boto3.client(
        "dynamodb",
        config=Config(
            connect_timeout=1,
            read_timeout=1,
            retries={"mode": "standard", "total_max_attempts": 2},
        ),
    )
    repository = DynamoLocationRepository(
        client,
        table_name=os.environ["TABLE_NAME"],
        index_name=os.environ["GSI1_NAME"],
    )
    return LocationResolver(repository)


def handle(
    event: dict[str, Any],
    *,
    resolver_provider: Callable[[], LocationResolver],
    time_left: TimeLeft,
    request_id: str,
) -> Response:
    """Process one request. Dependencies are arguments, so tests need no AWS."""
    log: dict[str, Any] = {"event": "resolve_location", "request_id": request_id}
    is_v2 = isinstance(event, dict) and event.get("routeKey") == V2_ROUTE_KEY
    submission: SubmittedAddressV2 | None = None
    if is_v2:
        log["api_version"] = "v2"
    try:
        log["api_request_id"] = _api_request_id(event)
        if is_v2:
            submission, include_candidates = parse_request_v2(event)
            submitted = to_v1(submission)
        else:
            submitted, include_candidates = parse_request(event)
        resolution = resolver_provider().resolve(
            submitted, include_candidates=include_candidates, time_left=time_left
        )
        log |= _describe(resolution)
        response = _json_response(
            _STATUS_CODES[resolution.status],
            resolution_to_json(resolution) | _submission_to_json(submission),
        )
    except LocationServiceError as error:
        if is_v2 and isinstance(error, InvalidAddressError):
            error.field = V2_FIELD_NAMES.get(error.field, error.field)
        response = _error_response(error, request_id, submission)
        log["error_class"] = type(error).__name__
        if isinstance(error, InvalidAddressError):
            log["field"] = error.field
        if isinstance(error, DependencyError):
            log |= {
                "dependency_operation": error.operation,
                "dependency_code": error.code,
                "attempts": error.attempts,
            }
    except Exception as error:  # noqa: BLE001 - the last line of defense
        # Log the type only. The message or traceback could quote an address.
        response = _error_response(error, request_id, submission)
        log["error_class"] = type(error).__name__

    status_code = log["status_code"] = response["statusCode"]
    level = logging.ERROR if status_code >= 500 else logging.INFO
    logger.log(level, json.dumps(log))
    return response


# -- request parsing --------------------------------------------------------


def parse_request(event: dict[str, Any]) -> tuple[SubmittedAddress, bool]:
    """Turn an API Gateway event into a typed address, checking only shape.

    Whether the address makes sense is decided later, and reported as 422.
    """
    address, include_candidates = _parse_envelope(event)
    if missing := _REQUIRED_FIELDS - address.keys():
        raise MalformedRequestError(f"address is missing: {', '.join(sorted(missing))}")
    _refuse_unknown_fields(address, _REQUIRED_FIELDS | _OPTIONAL_FIELDS)
    for name, value in address.items():
        if not isinstance(value, str):
            raise MalformedRequestError(f"address.{name} must be a string")
    return SubmittedAddress(**address), include_candidates


def parse_request_v2(event: dict[str, Any]) -> tuple[SubmittedAddressV2, bool]:
    """The same for V2, where any field may be null or left out."""
    address, include_candidates = _parse_envelope(event)
    _refuse_unknown_fields(address, _V2_FIELDS)
    values = {name: value for name, value in address.items() if value is not None}
    lines = values.pop("address_lines", [])
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise MalformedRequestError("address.address_lines must be a list of strings")
    for name, value in values.items():
        if not isinstance(value, str):
            raise MalformedRequestError(f"address.{name} must be a string or null")
    # A frozen object holding a list could still be changed through the list.
    return SubmittedAddressV2(address_lines=tuple(lines), **values), include_candidates


def _parse_envelope(event: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    payload = _load_json(_read_body(event))
    if not isinstance(payload, dict):
        raise MalformedRequestError("body must be a JSON object")
    if unknown := payload.keys() - {"address", "include_candidates"}:
        raise MalformedRequestError(f"body has {len(unknown)} unknown field(s)")

    include_candidates = payload.get("include_candidates", False)
    if not isinstance(include_candidates, bool):
        raise MalformedRequestError("include_candidates must be true or false")

    address = payload.get("address")
    if not isinstance(address, dict):
        raise MalformedRequestError("address must be a JSON object")
    return address, include_candidates


def _refuse_unknown_fields(address: dict[str, Any], known: frozenset[str]) -> None:
    if unknown := address.keys() - known:
        # Counted, not quoted: a misplaced value could be personal data.
        raise MalformedRequestError(f"address has {len(unknown)} unknown field(s)")


def _read_body(event: dict[str, Any]) -> bytes:
    body = event.get("body") if isinstance(event, dict) else None
    if not isinstance(body, str) or not body:
        raise MalformedRequestError("a JSON body is required")
    if event.get("isBase64Encoded"):
        try:
            raw = base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError):
            raise MalformedRequestError("body is not valid base64") from None
    else:
        raw = body.encode("utf-8", errors="surrogatepass")
    if len(raw) > MAX_BODY_BYTES:
        raise MalformedRequestError(f"body must be at most {MAX_BODY_BYTES} bytes")
    return raw


def _load_json(raw: bytes) -> Any:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        # json.loads would silently keep the last of two "city" fields.
        result = dict(pairs)
        if len(result) != len(pairs):
            raise MalformedRequestError("body repeats a field name")
        return result

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicates)
    except (ValueError, RecursionError):  # includes decoding and JSON errors
        raise MalformedRequestError("body is not valid JSON") from None


def _api_request_id(event: Any) -> str | None:
    context = event.get("requestContext") if isinstance(event, dict) else None
    return context.get("requestId") if isinstance(context, dict) else None


# -- response building ------------------------------------------------------


def resolution_to_json(resolution: Resolution) -> dict[str, Any]:
    """List every public field by name, so new model fields stay private."""
    body: dict[str, Any] = {
        "status": resolution.status,
        "location_id": resolution.location.location_id,
        "standardized_address": asdict(resolution.location.address),
        "identity_version": IDENTITY_VERSION,
        "normalization_version": resolution.location.normalization_version,
    }
    if resolution.discovery is not None:
        body["candidate_discovery"] = _discovery_to_json(
            resolution.discovery, exclude_id=resolution.location.location_id
        )
    return body


def _discovery_to_json(
    discovery: CandidateDiscovery, *, exclude_id: str
) -> dict[str, Any]:
    return {
        "status": discovery.status,
        "advisory": True,
        "candidates": [
            {
                "location_id": candidate.record.location_id,
                "standardized_address": asdict(candidate.record.address),
                "similarity_score": candidate.similarity_score,
                "differences": list(candidate.differences),
            }
            for candidate in discovery.candidates
            # A lost race can make the answer itself show up as a candidate.
            if candidate.record.location_id != exclude_id
        ],
    }


def _submission_to_json(submission: SubmittedAddressV2 | None) -> dict[str, Any]:
    """Give a V2 caller its own input back, because nothing here stores it.

    This goes into the response body only, never into a log or a message. V1
    has no submission to return, so its responses do not change.
    """
    if submission is None:
        return {}
    return {"submission": asdict(submission), "submission_stored": False}


def _error_response(
    error: Exception, request_id: str, submission: SubmittedAddressV2 | None
) -> Response:
    detail: dict[str, Any]
    headers: dict[str, str] = {}
    match error:
        case MalformedRequestError():
            status_code = 400
            detail = {"code": "MALFORMED_REQUEST", "message": str(error)}
        case InvalidAddressError():
            status_code = 422
            detail = {
                "code": error.code,
                "field": error.field,
                "message": str(error),
            }
        case DependencyUnavailableError():
            status_code = 503
            headers["retry-after"] = "1"
            detail = {
                "code": "TEMPORARILY_UNAVAILABLE",
                "message": "the service is temporarily unavailable; try again",
            }
        case IntegrityError():
            status_code = 500
            detail = {
                "code": "INTEGRITY_FAILURE",
                "message": "stored location data is inconsistent",
            }
        case _:
            status_code = 500
            detail = {"code": "INTERNAL_ERROR", "message": "an internal error occurred"}
    body = {"error": detail, "request_id": request_id}
    body |= _submission_to_json(submission)
    return _json_response(status_code, body, headers)


def _json_response(
    status_code: int, body: dict[str, Any], headers: dict[str, str] | None = None
) -> Response:
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json", **(headers or {})},
        "body": json.dumps(body),
        "isBase64Encoded": False,
    }


def _describe(resolution: Resolution) -> dict[str, Any]:
    """Facts for the log line: outcomes and counts, never address text."""
    facts: dict[str, Any] = {
        "result": resolution.status,
        "write_attempts": resolution.write_attempts,
    }
    if (discovery := resolution.discovery) is not None:
        facts["candidate_status"] = discovery.status
        facts["candidate_count"] = len(discovery.candidates)
        if discovery.failure:
            facts["candidate_failure"] = discovery.failure
    return facts
