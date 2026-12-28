"""Analytics events, each sent on its own call.

An event a request tracked, and one tracked with no request at all, is posted
to the report address of the customer's own API host, signed like a usage
report, with a body that names ``events``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime
from typing import TYPE_CHECKING, Any

from . import _vocabulary as v
from ._background_usage import BackgroundUsageReports, _check_report_url
from ._product_events import EventFactory, Properties, compact, fail
from ._track import record_event, warn_not_recorded

if TYPE_CHECKING:
    from ._context import Context


def events_report_body(
    subscriber_id: str, events: list[dict[str, Any]], *, request_id: str | None = None
) -> bytes:
    """Return the body on the wire: compact JSON, its keys in the order every SDK writes."""
    body: dict[str, Any] = {
        v.EVENTS_VERSION: v.PRODUCT_EVENTS_VERSION,
        v.SUBSCRIBER_ID: subscriber_id,
    }
    if request_id:
        body[v.REQUEST_ID] = request_id
    body[v.EVENTS] = events
    return compact(body).encode()


class EventReports(BackgroundUsageReports):
    """The part of a :class:`Client` that sends analytics events."""

    _submit_event: Callable[[Callable[[], Any]], Future[Any]]

    def track(
        self,
        *,
        subscriber_id: str,
        report_url: str,
        name: str,
        properties: Properties | None = None,
        at: datetime | int | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Record that something happened for a customer, when no request caused it.

        A nightly export finished, a sandbox started, an import failed. Inside
        a request use :meth:`Context.track`, which needs no customer or
        address.

        Events are for analytics only: they are never billed and need no
        declaration in the business. This never raises. An event that cannot
        be recorded is dropped, and a logged warning says why. It needs no
        startup call, so a worker that serves no requests can track too::

            fs.track(
                subscriber_id=job.subscriber_id,
                report_url=job.report_url,
                name="export.finished",
                properties={"format": "csv", "rows": job.rows},
                dedupe_key=str(job.id),
                at=job.finished_at,
            )

        The call returns once the platform has answered, and is tried again a
        few times while the platform is busy. In async code use
        :meth:`track_async`.

        Args:
            subscriber_id: The customer: ``signed_context.subscriber_id`` of
                one of their requests.
            report_url: The customer's :attr:`Context.report_url`, from one of
                their requests.
            name: What happened, in lowercase words joined by dots, such as
                ``"export.finished"``.
            properties: Up to 8 values that describe it: text of up to 64
                bytes on one line, numbers and bools, under names of lowercase
                letters, digits and ``_``. One that cannot be stored is left
                out with a logged warning, and the event is still recorded.
            at: When it happened, if not now: a datetime with a time zone, or
                milliseconds since 1970.
            dedupe_key: Your name for this event, as text, the same on every
                retry: the same name and key for the same customer records it
                once. Two customers can use the same key. An empty key is no
                key. Pass ``at`` with it, so that a retry on a later day is
                not counted again on that day.
        """
        with self._in_flight():
            self._record(subscriber_id, report_url, name, properties, at, dedupe_key)

    async def track_async(
        self,
        *,
        subscriber_id: str,
        report_url: str,
        name: str,
        properties: Properties | None = None,
        at: datetime | int | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Like :meth:`track`, without blocking the event loop."""

        def record() -> None:
            self._record(subscriber_id, report_url, name, properties, at, dedupe_key)

        sending = self._start(record, name)
        if sending is not None:
            # The send runs to its end even if this task is cancelled.
            await asyncio.shield(asyncio.wrap_future(sending))

    def _start(self, record: Callable[[], None], name: object) -> Future[Any] | None:
        """Start recording in the background, or warn that it could not start."""
        try:
            return self._submit_event(record)
        except Exception as error:
            warn_not_recorded(self._logger.warning, name, error)
            return None

    def _record(
        self,
        subscriber_id: str,
        report_url: str,
        name: str,
        properties: object,
        at: object,
        dedupe_key: object,
    ) -> None:
        def send(
            event_name: str, stored: Properties | None, *, dedupe_key: str | None, at: int | None
        ) -> None:
            # A dedupe key is the customer's own.
            factory = EventFactory(subscriber_id)
            event = factory.create(event_name, stored, dedupe_key=dedupe_key, at=at)
            self._send_events(report_url, subscriber_id, [event])

        record_event(send, self._logger.warning, name, properties, at=at, dedupe_key=dedupe_key)

    def _send_request_events(self, context: Context, events: list[dict[str, Any]]) -> None:
        """Send the events a verified request tracked.

        Raises:
            FartherShoreError: They were not sent.
        """
        signed = context.signed_context
        if signed is None or not signed.subscriber_id:
            fail(
                v.ProductEventErrorCode.MISSING_CUSTOMER,
                "this request names no customer to record the event for",
            )
        self._send_events(
            context.report_url, signed.subscriber_id, events, request_id=context.request_id
        )

    def _send_events(
        self,
        report_url: str,
        subscriber_id: str,
        events: list[dict[str, Any]],
        *,
        request_id: str | None = None,
    ) -> None:
        """Sign the events like a usage report and send them until the platform answers.

        Raises:
            FartherShoreError: The customer or the address is missing, or the
                platform did not take the events.
        """
        if not isinstance(subscriber_id, str) or not subscriber_id.strip():
            fail(
                v.ProductEventErrorCode.MISSING_CUSTOMER,
                "track needs the customer: signed_context.subscriber_id of one of their requests",
            )
        _check_report_url(report_url)
        body = events_report_body(subscriber_id, events, request_id=request_id)
        self._delivery.send(report_url, self._secret_key, body, _taken)


def _taken(_response: object) -> None:
    """Any accepting answer means the events were taken: it carries nothing to read."""
