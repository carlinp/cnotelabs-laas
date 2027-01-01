"""Exceptions that separate "your input is wrong" from "our dependency failed".

Every message here is a fixed, address-free string. That is a rule, not a
habit: messages reach API callers and logs, and neither may contain addresses.
"""


class LocationServiceError(Exception):
    """Base class, so a boundary can catch everything this service raises."""


class MalformedRequestError(LocationServiceError):
    """The request is not valid JSON or does not have the documented shape."""


class InvalidAddressError(LocationServiceError):
    """The request is well formed, but the address is unsupported or unsafe."""

    code = "INVALID_ADDRESS"  # what API callers see

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class InsufficientAddressError(InvalidAddressError):
    """Parts that we refuse to guess, such as the country, are missing (V2)."""

    code = "INSUFFICIENT_ADDRESS"


class UnsupportedAddressError(InvalidAddressError):
    """V2 can represent this address, but this service cannot resolve it."""

    code = "UNSUPPORTED_ADDRESS"


class DependencyError(LocationServiceError):
    """DynamoDB rejected a call in a way that retrying will not fix."""

    def __init__(self, operation: str, code: str, attempts: int = 1) -> None:
        super().__init__(f"{operation} failed with {code}")
        self.operation = operation
        self.code = code
        self.attempts = attempts


class DependencyUnavailableError(DependencyError):
    """A transient DynamoDB failure outlasted the retry budget."""


class IntegrityError(LocationServiceError):
    """Stored records contradict each other, so no answer can be trusted."""


class LocationIdCollisionError(LocationServiceError):
    """A freshly generated location ID already belongs to another location."""
