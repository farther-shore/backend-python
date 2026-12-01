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

from . import _routes, _wire
from ._errors import Code, FartherShoreError
from ._webhooks import MAX_BODY_BYTES as WEBHOOK_MAX_BODY_BYTES
from ._webhooks import WEBHOOK_PATH

__all__ = [
    "CONTEXT_KEY",
    "JSON_CONTENT_TYPE",
    "SIGNATURE_HEADER",
    "WEBHOOK_MAX_BODY_BYTES",
    "WEBHOOK_PATH",
    "ResponseState",
    "declared_length",
    "is_platform_header",
    "json_body",
    "refusal",
    "route_path",
    "too_large",
]

CONTEXT_KEY = "farthershore"
"""The name the verified context is stored under in request-scoped state."""

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
"""The content type of every response the SDK writes itself."""

SIGNATURE_HEADER = _wire.HEADER_SIGNATURE
"""The header whose absence means a request did not come through the gateway."""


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


def json_body(body: Mapping[str, Any]) -> bytes:
    """Encode a response body the way every SDK response is encoded."""
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def refusal(error: FartherShoreError) -> tuple[int, bytes]:
    """Return the status and encoded body that answer a refused request."""
    status, body = error.to_response()
    return status, json_body(body)


def too_large() -> FartherShoreError:
    """Return the error for a request body over the platform ceiling."""
    return FartherShoreError(
        Code.BODY_TOO_LARGE, f"request body exceeds the {_wire.MAX_BODY_BYTES}-byte limit"
    )


def declared_length(value: str | None) -> int | None:
    """Parse a Content-Length header, or return ``None`` when it is not a number."""
    if value is None or not value.isascii() or not value.isdigit():
        return None
    return int(value)


def route_path(template: str, *, angle_brackets: bool = False) -> str:
    """Convert a framework's route template to the platform's form.

    ``/items/{id:int}`` becomes ``/items/{id}``. Pass ``angle_brackets`` for
    templates written ``/items/<int:id>``.
    """
    return _routes.path_from_template(template, flask=angle_brackets)


def is_platform_header(name: str) -> bool:
    """Return whether a request header belongs to the platform and must be removed."""
    # An underscore spelling reaches a WSGI app as the same variable.
    return name.lower().replace("_", "-").startswith(_wire.HEADER_PREFIX)
