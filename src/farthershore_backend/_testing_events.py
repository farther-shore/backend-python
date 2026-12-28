"""The analytics events a :class:`~farthershore_backend.testing.FakePlatform` records."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from . import _vocabulary as v
from ._product_events import ProductEventError, validate_reported_events

_KNOWN = frozenset({v.EVENTS_VERSION, v.SUBSCRIBER_ID, v.REQUEST_ID, v.EVENTS})
_NAME = "name"
_PROPERTIES = "properties"


@dataclass(frozen=True)
class TrackedEvent:
    """An analytics event the backend tracked.

    Attributes:
        name: What happened, such as ``"report.exported"``.
        properties: What describes it. Empty when it has none.
        id: The event's id. Events tracked with the same name and
            ``dedupe_key`` for the same customer share one.
        at: When it happened, in milliseconds since 1970, when the backend
            said so.
        subscriber_id: The customer it is about.
        request_id: The request that tracked it. ``None`` for an event
            tracked with no request.
    """

    name: str
    properties: Mapping[str, str | int | float | bool] = field(default_factory=dict)
    id: str = ""
    at: int | None = None
    subscriber_id: str = ""
    request_id: str | None = None


def is_events_report(report: object) -> bool:
    """Whether a body sent to the report address carries events, not usage."""
    return isinstance(report, dict) and v.EVENTS in report


def events_of_report(report: Mapping[str, Any]) -> list[TrackedEvent] | None:
    """Read a report of events as the platform accepts it, or ``None`` when it would refuse."""
    request_id = report.get(v.REQUEST_ID)
    events: Any = report.get(v.EVENTS)
    if (
        not report.keys() <= _KNOWN
        or not _named(report.get(v.SUBSCRIBER_ID))
        or not (request_id is None or _named(request_id))
    ):
        return None
    try:
        validate_reported_events({v.EVENTS_VERSION: report.get(v.EVENTS_VERSION), v.EVENTS: events})
    except ProductEventError:
        return None
    return [
        TrackedEvent(
            name=event[_NAME],
            properties=dict(event.get(_PROPERTIES, {})),
            id=event[v.ID],
            at=event.get(v.AT),
            subscriber_id=report[v.SUBSCRIBER_ID],
            request_id=report.get(v.REQUEST_ID),
        )
        for event in events
    ]


def _named(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


class Tracked:
    """The events a fake platform was sent, each listed once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[TrackedEvent] = []
        self._ids: set[str] = set()

    def listed(self) -> list[TrackedEvent]:
        """Return the events as they arrived, each once."""
        with self._lock:
            return list(self._events)

    def receive(self, report: Mapping[str, Any]) -> bool:
        """Take a report of events. ``False`` when the platform would refuse it."""
        events = events_of_report(report)
        if events is None:
            return False
        with self._lock:
            for event in events:
                # The platform counts an event once per id, however often it is sent.
                if event.id not in self._ids:
                    self._ids.add(event.id)
                    self._events.append(event)
        return True
