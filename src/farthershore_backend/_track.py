"""Tracking an analytics event for a builder: it never fails their code.

The reporter refuses an event it cannot record. A builder's handler must not
break over analytics, so what they call wraps the reporter: whatever cannot be
recorded is left out, and one warning says what and why.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from . import _vocabulary as v
from ._errors import FartherShoreError
from ._product_events import fail
from ._properties import MAX_PROPERTY_BYTES, keep_storable, storable_number, storable_text
from ._warnings import _safe_warn, quoted

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)


def storable_event_properties(given: object) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the properties an event stores, in name order, and the names of the rest.

    Unlike a measurement, an event also stores numbers. ``None`` when nothing
    is kept. It never fails.
    """
    kept, dropped = keep_storable(given, v.MAX_EVENT_PROPERTIES, _storable)
    if not kept:
        return None, dropped
    return kept, dropped


def _storable(value: object) -> bool:
    return storable_number(value) or storable_text(value)


def record_event(
    track: Callable[..., None],
    on_warn: Callable[[str], None] | None,
    name: object,
    properties: object = None,
    *,
    at: object = None,
    dedupe_key: object = None,
) -> None:
    """Track an event through ``track`` without ever raising.

    ``track`` takes the name, the properties that can be stored, and
    ``dedupe_key`` and ``at`` (in milliseconds) as keywords. It raises when the
    event is not recorded, and that becomes a warning here.
    """
    what = _call(name)
    try:
        stored, dropped = storable_event_properties(properties)
        if dropped:
            names = ", ".join(map(quoted, dropped))
            _safe_warn(
                on_warn,
                f"{what} left out what analytics cannot store: properties {names}. "
                f"An event carries up to {v.MAX_EVENT_PROPERTIES}; a name "
                'is lowercase letters, digits and "_", a value is a number, a boolean or up to '
                f"{MAX_PROPERTY_BYTES} bytes of text on one line. The event keeps the rest.",
            )
        track(name, stored, dedupe_key=dedupe_key, at=_milliseconds(at))
    except Exception as error:
        warn_not_recorded(on_warn, name, error)


def warn_not_recorded(
    on_warn: Callable[[str], None] | None, name: object, error: Exception
) -> None:
    """Warn that an event was dropped, and why."""
    _safe_warn(on_warn, f"{_call(name)} was not recorded: {reason_of(error)}")


def _call(name: object) -> str:
    """The call a warning is about, such as ``track("report.exported")``."""
    try:
        return f"track({quoted(name)})"
    except Exception:
        return f"track({type(name).__name__})"


def _milliseconds(at: object) -> object:
    """A datetime is its milliseconds since 1970; anything else is the reporter's to judge."""
    if not isinstance(at, datetime):
        return at
    if at.utcoffset() is None:
        fail(
            v.ProductEventErrorCode.INVALID_EVENT_TIME,
            "at must be a datetime with a time zone, such as datetime.now(timezone.utc), "
            "or milliseconds since 1970",
        )
    return (at - _EPOCH) // _MILLISECOND


def reason_of(error: Exception) -> str:
    """Why something failed, in the words a warning carries."""
    if isinstance(error, FartherShoreError):
        return error.message
    return str(error)
