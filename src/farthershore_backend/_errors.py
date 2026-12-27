"""The errors the SDK raises.

Every one is a :class:`FartherShoreError`::

    FartherShoreError                  code, status, message
    ├── ConfigurationError (ValueError)  a client option cannot be honoured
    ├── UsageError (ValueError)          usage passed to report is malformed
    ├── ReportError                      well-formed usage was not recorded
    └── WebhookVerificationError         a webhook signature or timestamp failed
"""

from __future__ import annotations

from collections.abc import Mapping

from . import _names
from ._vocabulary import (
    ErrorCode,
    ProductCostErrorCode,
    ProductEventErrorCode,
    Transport,
    WebhookVerificationReason,
    status_for_code,
)


class FartherShoreError(Exception):
    """The base of every error this package raises.

    Raised as is when a request fails verification, and by
    :func:`require_principal`, :func:`require_permission`,
    :func:`require_member` and :func:`require_service`. The middleware
    answers an error that has a :attr:`status` with that status and the JSON
    body ``{"error": "<code>"}``. An error without one propagates.

    Attributes:
        code: A stable, machine-readable reason, the same in every Farther
            Shore backend SDK. ``None`` only on a :class:`ReportError` and a
            :class:`WebhookVerificationError`, which carry their own reason.
        status: The HTTP status the code is answered with, from
            :func:`status_for_code`. ``None`` for an error that is raised to
            your code and never answered.
        message: A description for logs. It is never sent to the caller.
        details: Extra string fields merged into the response body. A
            ``route_unknown`` error names the ``routeId`` that was not served,
            and a signature refusal may say its ``reason``, one of
            :class:`SignatureRefusalReason`.
        required_permission: The permission a ``permission_denied`` error was
            raised for. It is not sent in the response.
    """

    code: ErrorCode | ProductEventErrorCode | ProductCostErrorCode | None
    status: int | None

    def __init__(
        self,
        code: ErrorCode | ProductEventErrorCode | ProductCostErrorCode,
        message: str,
        *,
        details: Mapping[str, str] | None = None,
        required_permission: str | None = None,
    ) -> None:
        if not isinstance(code, (ErrorCode, ProductEventErrorCode, ProductCostErrorCode)):
            raise TypeError("code must be an ErrorCode")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.status = None
        if isinstance(code, ErrorCode):
            self.status = status_for_code(code)
        self.message = message
        self.details: Mapping[str, str] = dict(details or {})
        self.required_permission = required_permission

    def to_response(self) -> tuple[int, dict[str, str]]:
        """Return the HTTP status and JSON body for this error.

        Raises:
            ValueError: The error is never answered: it has no status.
        """
        if self.code is None or self.status is None:
            raise ValueError(f"{type(self).__name__} is not answered over HTTP")
        return self.status, {**self.details, _names.FIELD_ERROR: self.code.value}


class ConfigurationError(FartherShoreError, ValueError):
    """A :class:`Client` option cannot be honoured. Its code is ``invalid_configuration``."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.INVALID_CONFIGURATION, message)


class UsageError(FartherShoreError, ValueError):
    """A :class:`Usage` is malformed, or cannot be added to this request.

    Attributes:
        code: ``invalid_meter_key``, ``invalid_meter_value``,
            ``invalid_units_consumed`` or ``invalid_background_usage``.
    """


class ReportError(FartherShoreError):
    """Usage was well formed but could not be recorded.

    Attributes:
        transport: The lane the report was sent on.
        reason: Why it was not recorded.
        platform_code: The platform's error code, when it refused the delivery.
        platform_message: The platform's message, when it refused the delivery.
        platform_status: The platform's HTTP status, when it refused the delivery.
    """

    def __init__(
        self,
        reason: str,
        *,
        transport: Transport = Transport.POST_STREAM,
        platform_code: str | None = None,
        platform_message: str | None = None,
        platform_status: int | None = None,
    ) -> None:
        Exception.__init__(self, f"usage not recorded: {reason}")
        self.code = None
        self.status = None
        self.message = reason
        self.details = {}
        self.required_permission = None
        self.transport: Transport = transport
        self.reason = reason
        self.platform_code = platform_code
        self.platform_message = platform_message
        self.platform_status = platform_status


class WebhookVerificationError(FartherShoreError):
    """A webhook delivery failed its signature or timestamp check.

    Attributes:
        reason: Which check failed.
        detail: What exactly was wrong, where that says more than the reason:
            a :class:`SignatureRefusalReason` or an :class:`ErrorCode` value,
            ``key_ids`` or ``malformed_body``. ``None`` otherwise.
    """

    def __init__(self, reason: WebhookVerificationReason, detail: str | None = None) -> None:
        Exception.__init__(self, reason.value)
        self.code = None
        self.status = None
        self.message = reason.value
        self.details = {}
        self.required_permission = None
        self.reason = reason
        self.detail = detail
