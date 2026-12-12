"""Request-local analytics state and in-band usage custody."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol

from . import _vocabulary as v
from ._product_costs import CostFactory, ProductCostError
from ._product_costs import validate_envelope as validate_cost_envelope
from ._product_events import ProductEventError, Properties, RequestEvents
from ._vocabulary import ProductEventErrorCode


class AnalyticsReporter(Protocol):
    """The response seam needed to stamp request analytics."""

    def stamp_analytics(
        self,
        prepare: Callable[[], tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]],
    ) -> bool:
        """Prepare and accept analytics atomically with response completion."""
        ...


class RequestAnalytics(RequestEvents):
    """Keep event and cost state outside billable usage custody."""

    def __init__(
        self,
        reporter: AnalyticsReporter,
        on_warn: Callable[[str], None] | None,
    ) -> None:
        super().__init__(on_warn)
        self._reporter = reporter
        self.costs: list[dict[str, Any]] = []
        self._cost_factory = CostFactory()

    def track(
        self,
        name: str,
        properties: Properties | None = None,
        *,
        dedupe_key: str | None = None,
        at: int | None = None,
    ) -> None:
        """Accumulate analytics only while the signed response lane is open."""

        def prepare() -> tuple[list[dict[str, Any]], None]:
            return self.prepare(name, properties, dedupe_key, at), None

        if not self._reporter.stamp_analytics(prepare):
            self._reject(events=True)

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

        def prepare() -> tuple[None, list[dict[str, Any]]]:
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
            return None, costs

        if not self._reporter.stamp_analytics(prepare):
            self._reject(events=False)

    def _reject(self, *, events: bool) -> None:
        message = (
            "Response headers are closed or signing failed; use events.sign and events.send "
            "for responses without in-band usage."
        )
        if events:
            raise ProductEventError(ProductEventErrorCode.INVALID_BATCH, message)
        raise ProductCostError(v.ProductCostErrorCode.INVALID_BATCH, message)

    def warn_costs(self) -> None:
        """Drop pending costs, warning once even when the logger fails."""
        if not self.costs:
            return
        self.costs = []
        self._warn("costs")
