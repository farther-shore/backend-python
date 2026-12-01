from __future__ import annotations

from collections.abc import Mapping

from ._values import Value


class Code(Value):
    """A stable reason a request was refused, the same in every Farther Shore SDK."""

    MISSING_SIGNATURE = "missing_signature"
    MALFORMED_SIGNATURE = "malformed_signature"
    UNKNOWN_KEY_ID = "unknown_key_id"
    JWKS_UNAVAILABLE = "jwks_unavailable"
    BAD_SIGNATURE = "bad_signature"
    BODY_HASH_MISMATCH = "body_hash_mismatch"
    ROUTE_MISMATCH = "route_mismatch"
    CLOCK_SKEW = "clock_skew"
    EXPIRED_SIGNATURE = "expired_signature"
    REPLAYED_NONCE = "replayed_nonce"
    BODY_TOO_LARGE = "body_too_large"
    ENVIRONMENT_MISMATCH = "environment_mismatch"
    ENVIRONMENT_UNKNOWN = "environment_unknown"
    MISSING_TOKEN = "missing_token"
    INVALID_TOKEN = "invalid_token"
    CONTEXT_UNVERIFIED = "context_unverified"
    MEMBER_SUBJECT_REQUIRED = "member_subject_required"
    SERVICE_SUBJECT_REQUIRED = "service_subject_required"
    SURFACE_NOT_ALLOWED = "surface_not_allowed"
    ROUTE_UNKNOWN = "route_unknown"
    PRINCIPAL_REQUIRED = "principal_required"
    PERMISSION_DENIED = "permission_denied"
    INVALID_METER_KEY = "invalid_meter_key"
    INVALID_METER_VALUE = "invalid_meter_value"
    INVALID_UNITS_CONSUMED = "invalid_units_consumed"
    WEBHOOK_SECRETS_UNAVAILABLE = "webhook_secrets_unavailable"
    WEBHOOK_SECRET_MISSING = "webhook_secret_missing"


class Transport(Value):
    """How a usage report reached the platform."""

    RESPONSE_HEADERS = "in_band"
    """It rode the response as signed headers, with no extra network call."""
    POST_STREAM = "post_stream"
    """It was delivered with a separate call after the response had started."""


def status_for_code(code: Code) -> int:
    """Return the HTTP status for a verification error code.

    413 for ``body_too_large``, 403 for ``surface_not_allowed`` and
    ``route_unknown``, and 401 for every other code.
    """
    if code is Code.BODY_TOO_LARGE:
        return 413
    if code in (Code.SURFACE_NOT_ALLOWED, Code.ROUTE_UNKNOWN):
        return 403
    return 401


class FartherShoreError(Exception):
    """A request was refused, or the SDK could not start.

    Raised when a request fails verification, and by :func:`require_principal`,
    :func:`require_permission`, :func:`require_member` and
    :func:`require_service`. The middleware turns it into the JSON body
    ``{"error": "<code>"}`` with :attr:`status`.

    Attributes:
        code: A stable, machine-readable reason, the same in every Farther
            Shore backend SDK.
        status: The HTTP status to respond with.
        message: A description for logs. It is never sent to the caller.
        details: Extra string fields merged into the response body. A
            ``route_unknown`` error names the ``routeId`` that was not served.
        required_permission: The permission a ``permission_denied`` error was
            raised for. It is not sent in the response.
    """

    def __init__(
        self,
        code: Code,
        message: str,
        *,
        status: int | None = None,
        details: Mapping[str, str] | None = None,
        required_permission: str | None = None,
    ) -> None:
        if not isinstance(code, Code):
            raise TypeError("code must be a Code")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.status = status if status is not None else status_for_code(code)
        self.message = message
        self.details: Mapping[str, str] = dict(details or {})
        self.required_permission = required_permission

    def to_response(self) -> tuple[int, dict[str, str]]:
        """Return the HTTP status and JSON body for this error."""
        return self.status, {**self.details, "error": self.code.value}


class UsageError(ValueError):
    """Usage passed to ``report`` or a stream meter is malformed.

    Attributes:
        code: ``invalid_meter_key``, ``invalid_meter_value`` or
            ``invalid_units_consumed``.
    """

    def __init__(self, code: Code, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ReportError(Exception):
    """Usage was well formed but could not be recorded.

    Attributes:
        transport: The lane the report was sent on.
        reason: Why it was not recorded.
        code: The platform's error code, when it refused the delivery.
        status: The platform's HTTP status, when it refused the delivery.
    """

    def __init__(
        self,
        reason: str,
        *,
        transport: Transport = Transport.POST_STREAM,
        code: str | None = None,
        message: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(f"usage not recorded: {reason}")
        self.transport: Transport = transport
        self.reason = reason
        self.code = code
        self.message = message
        self.status = status
