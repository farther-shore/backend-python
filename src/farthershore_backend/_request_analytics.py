"""A request's analytics: events sent on their own call, costs held for the usage headers."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from typing import Any, Protocol

from . import _vocabulary as v
from ._product_costs import CostFactory, ProductCostError
from ._product_costs import validate_envelope as validate_cost_envelope
from ._product_events import EventFactory, Properties
from ._track import warn_not_recorded
from ._warnings import _safe_warn

Costs = list[dict[str, Any]]


class AnalyticsReporter(Protocol):
    """The response seam needed to stamp a request's costs."""

    def stamp_analytics(self, prepare: Callable[[], Costs]) -> bool:
        """Prepare and accept costs atomically with response completion."""
        ...


class RequestAnalytics:
    """Keep event and cost state outside billable usage custody.

    An event never waits for the response: ``submit`` starts ``post_events``
    in the background, which sends it on its own call and raises when it is
    not taken. ``customer`` is the request's subscriber id, whose own a dedupe
    key is.
    """

    def __init__(
        self,
        reporter: AnalyticsReporter,
        on_warn: Callable[[str], None] | None,
        post_events: Callable[[list[dict[str, Any]]], None],
        submit: Callable[[Callable[[], Any]], Future[Any]],
        customer: str,
    ) -> None:
        self._reporter = reporter
        self._on_warn = on_warn
        self.costs: Costs = []
        self._cost_factory = CostFactory()
        self._event_factory = EventFactory(customer)
        self._events_lock = threading.Lock()
        self._post_events = post_events
        self._submit = submit

    def track(
        self,
        name: str,
        properties: Properties | None = None,
        *,
        dedupe_key: str | None = None,
        at: int | None = None,
    ) -> None:
        """Validate an event and start sending it on its own call.

        Nothing about the response changes what becomes of it. A send that
        fails is one warning: analytics never fails a request.

        Raises:
            ProductEventError: The event is malformed.
        """
        with self._events_lock:
            event = self._event_factory.create(name, properties, dedupe_key=dedupe_key, at=at)

        def send() -> None:
            try:
                self._post_events([event])
            except Exception as error:
                warn_not_recorded(self._on_warn, name, error)

        try:
            self._submit(send)
        except Exception as error:
            warn_not_recorded(self._on_warn, name, error)

    def cost(
        self,
        category: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        quantities: Mapping[str, int | float] | None = None,
        amount: str | None = None,
        currency: str | None = None,
        at: int | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Accumulate cost statements separately from billable usage."""

        def prepare() -> Costs:
            prepared = self._cost_factory.create(
                category,
                provider=provider,
                model=model,
                quantities=quantities,
                amount=amount,
                currency=currency,
                at=at,
                dedupe_key=dedupe_key,
            )
            costs = [*self.costs, prepared]
            validate_cost_envelope({v.COSTS_VERSION: v.PRODUCT_COSTS_VERSION, v.COSTS: costs})
            return costs

        if not self._reporter.stamp_analytics(prepare):
            raise ProductCostError(
                v.ProductCostErrorCode.INVALID_BATCH,
                "Response headers are closed or signing failed; use events.sign and events.send "
                "for responses without in-band usage.",
            )

    def warn_costs(self) -> None:
        """Drop pending costs, warning once even when the logger fails."""
        if not self.costs:
            return
        self.costs = []
        _safe_warn(
            self._on_warn,
            "analytics costs were not sent: use events.sign and events.send "
            "for responses without in-band usage.",
        )
