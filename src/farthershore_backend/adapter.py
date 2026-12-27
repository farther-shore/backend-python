"""Building blocks for writing a framework adapter.

The ASGI, WSGI, FastAPI, Flask and Django integrations are built from these
and from the package's public names, and so can an adapter for any other
framework. An application never needs this module.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from . import _names, _routes, _wire
from ._client import Client
from ._context import Context
from ._errors import FartherShoreError
from ._vocabulary import WEBHOOK_PATH, ErrorCode
from ._warnings import _safe_warn
from ._webhooks import MAX_BODY_BYTES as WEBHOOK_MAX_BODY_BYTES

__all__ = [
    "CONTENT_LENGTH_HEADER",
    "CONTENT_TYPE_HEADER",
    "CONTEXT_KEY",
    "JSON_CONTENT_TYPE",
    "PLATFORM_HEADER_PREFIX",
    "SIGNATURE_HEADER",
    "WEBHOOK_MAX_BODY_BYTES",
    "WEBHOOK_PATH",
    "ResponseState",
    "abandon",
    "already_read",
    "answers",
    "declared_length",
    "is_platform_header",
    "json_body",
    "log_refused",
    "quote_path",
    "read_first",
    "refusal",
    "route_path",
    "too_large",
]

CONTEXT_KEY = _names.CONTEXT_KEY
"""The name the verified context is stored under in request-scoped state."""

JSON_CONTENT_TYPE = _names.JSON_UTF8
"""The content type of every response the SDK writes itself."""

SIGNATURE_HEADER = _names.HEADER_SIGNATURE
"""The header whose absence means a request did not come through the gateway."""

PLATFORM_HEADER_PREFIX = _names.HEADER_PREFIX
"""The prefix of every request header the platform owns."""

CONTENT_TYPE_HEADER = _names.LOWER_CONTENT_TYPE
"""The content type header, as read from lower-cased request headers."""

CONTENT_LENGTH_HEADER = _names.LOWER_CONTENT_LENGTH
"""The content length header, as read from lower-cased request headers."""


# What stays as it is when a path is percent-encoded.
_PATH_SAFE = "/!$&'()*+,;=:@"


class ResponseState:
    """Tracks whether a response has started, and the usage headers to add to it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = False
        self._pending: dict[str, str] = {}

    def is_open(self) -> bool:
        """Return whether response headers can still be set."""
        with self._lock:
            return not self._started

    def set(self, headers: Mapping[str, str]) -> bool:
        """Remember headers to send with the response, unless it has started."""
        with self._lock:
            if self._started:
                return False
            self._pending.update(headers)
            return True

    def start(self) -> dict[str, str]:
        """Mark the response started and return the headers to send with it."""
        with self._lock:
            self._started = True
            return dict(self._pending)

    def discard(self) -> bool:
        """Forget the headers of a response that will not be sent.

        Returns ``False``, and changes nothing, once the response has started.
        """
        with self._lock:
            if self._started:
                return False
            self._started = True
            self._pending.clear()
            return True


def abandon(state: ResponseState, context: Context) -> None:
    """Drop the usage reported for a response that was never sent.

    Call it when the handler failed before its response started, including
    when the framework answers that failure itself with a 500: the caller got
    no result, so nothing the request reported is recorded.
    """
    if state.discard():
        context.discard()


def json_body(body: Mapping[str, Any]) -> bytes:
    """Encode a response body the way every SDK response is encoded."""
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def answers(error: FartherShoreError) -> bool:
    """Return whether an error is answered over HTTP, rather than propagated.

    An error with a status (a refused request) is answered. One without
    (malformed usage, a report that was not recorded) propagates to the
    framework like any other exception.
    """
    return error.status is not None


def refusal(error: FartherShoreError) -> tuple[int, bytes]:
    """Return the status and encoded body that answer a refused request."""
    status, body = error.to_response()
    return status, json_body(body)


def too_large() -> FartherShoreError:
    """Return the error for a request body over the platform ceiling."""
    return FartherShoreError(
        ErrorCode.BODY_TOO_LARGE, f"request body exceeds the {_wire.MAX_BODY_BYTES}-byte limit"
    )


def already_read(missing: int) -> FartherShoreError:
    """Return the error for a body that was read before the SDK could verify it."""
    return FartherShoreError(
        ErrorCode.RAW_BODY_UNAVAILABLE,
        f"request body is {missing} bytes short of its declared length; "
        "read it only after the SDK has verified it",
    )


def read_first() -> FartherShoreError:
    """Return the error for a body that something read, whole, before the SDK ran."""
    return FartherShoreError(
        ErrorCode.RAW_BODY_UNAVAILABLE,
        "request body was read before the SDK could verify it; "
        "read it only after the SDK has verified it",
    )


def log_refused(client: Client, error: FartherShoreError) -> None:
    """Write one warning about a request that failed verification.

    It names the error code, its precise reason and the SDK's own
    explanation, never a header, a key or a body.
    """
    code = str(error.code)
    reason = error.details.get(_names.FIELD_REASON)
    if reason is not None:
        code = f"{code}, {reason}"
    _safe_warn(client._logger.warning, "request rejected (%s): %s", code, error.message)


def declared_length(value: str | None) -> int | None:
    """Parse a Content-Length header, or return ``None`` when it is not a number."""
    if value is None or not value.isascii() or not value.isdigit():
        return None
    return int(value)


def quote_path(path: str | bytes) -> str:
    """Percent-encode a path that the server only provides decoded.

    It cannot tell an encoded ``/`` from a literal one, so use the raw path
    where the server provides it.
    """
    return quote(path, safe=_PATH_SAFE)


def route_path(template: str, *, angle_brackets: bool = False) -> str:
    """Convert a framework's route template to the platform's form.

    ``/items/{id:int}`` becomes ``/items/{id}``. Pass ``angle_brackets`` for
    templates written ``/items/<int:id>``.
    """
    return _routes.path_from_template(template, flask=angle_brackets)


def is_platform_header(name: str) -> bool:
    """Return whether a request header belongs to the platform and must be removed."""
    # An underscore spelling reaches a WSGI app as the same variable.
    return name.lower().replace("_", "-").startswith(_names.HEADER_PREFIX)
