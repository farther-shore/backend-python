"""The verified request a handler receives."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping
from datetime import datetime

from ._claims import Principal, SignedContext
from ._platform import Environment
from ._product_events import Properties
from ._stream_meter import StreamMeter
from ._usage import Reporter, ReportResult, Usage
from ._warnings import _safe_warn


class Context:
    """A request the gateway signed and this SDK verified.

    It says who the caller is, reports what the request used, and tracks what
    happened for analytics. The middleware attaches one to every request it
    lets through. It can be handed to a thread or task that outlives the
    handler, to report usage for work finished later. Its attributes are
    read-only.

    Attributes:
        environment: The environment the request was made in.
        request_id: Identifies this request across the platform.
        business_id: The business the request is for.
        backend_id: The backend the gateway routed to.
        route_id: The id of the route the gateway matched.
        policy_version: The version of the business's rules the gateway
            applied.
        signed_at: When the gateway signed the request.
        body_hash: The SHA-256 of the request body, as signed.
        environment_epoch: The version of the environment the gateway served
            the request under. It changes when an environment is deleted and
            created again.
        report_url: Where usage for this customer is reported. Save it with
            work that outlives the request, for
            :meth:`Client.report_background_usage` and :meth:`Client.track`.
        principal: The verified caller, or ``None`` when the request carried
            none. :func:`require_principal` refuses such a request and
            returns a :class:`CallerContext`, whose principal is never
            ``None``.
        permissions: The caller's permissions. ``None`` means the request
            carried no permission set, which holds no permission. Check them
            with :func:`has_permission` and :func:`require_permission`.
        unassigned_product_permissions: The permissions the business allows
            by default for this request.
        roles: The caller's role keys, for display and audit.
        signed_context: The claims ``principal`` was derived from.
    """

    __slots__ = (
        "_backend_id",
        "_body_hash",
        "_business_id",
        "_environment",
        "_environment_epoch",
        "_meter",
        "_meter_lock",
        "_on_stream_warning",
        "_policy_version",
        "_principal",
        "_report_url",
        "_reporter",
        "_request_id",
        "_route_id",
        "_settle",
        "_signed_at",
        "_signed_context",
        "_stream_warning",
    )

    def __init__(
        self,
        *,
        environment: Environment,
        request_id: str,
        business_id: str,
        backend_id: str,
        route_id: str,
        policy_version: str,
        signed_at: datetime,
        body_hash: str,
        environment_epoch: int,
        report_url: str,
        principal: Principal | None,
        signed_context: SignedContext | None,
        reporter: Reporter,
        settle: Callable[[StreamMeter, bool], None],
        stream_warning: str | None = None,
        on_stream_warning: Callable[[str], None] | None = None,
    ) -> None:
        self._environment = environment
        self._request_id = request_id
        self._business_id = business_id
        self._backend_id = backend_id
        self._route_id = route_id
        self._policy_version = policy_version
        self._signed_at = signed_at
        self._body_hash = body_hash
        self._environment_epoch = environment_epoch
        self._report_url = report_url
        self._principal = principal
        self._signed_context = signed_context
        self._reporter = reporter
        self._settle = settle
        self._stream_warning = stream_warning
        self._on_stream_warning = on_stream_warning
        self._meter_lock = threading.Lock()
        self._meter: StreamMeter | None = None

    @property
    def environment(self) -> Environment:
        """The environment the request was made in."""
        return self._environment

    @property
    def request_id(self) -> str:
        """Identifies this request across the platform."""
        return self._request_id

    @property
    def business_id(self) -> str:
        """The business the request is for."""
        return self._business_id

    @property
    def backend_id(self) -> str:
        """The backend the gateway routed to."""
        return self._backend_id

    @property
    def route_id(self) -> str:
        """The id of the route the gateway matched."""
        return self._route_id

    @property
    def policy_version(self) -> str:
        """The version of the business's rules the gateway applied."""
        return self._policy_version

    @property
    def signed_at(self) -> datetime:
        """When the gateway signed the request."""
        return self._signed_at

    @property
    def body_hash(self) -> str:
        """The SHA-256 of the request body, as signed."""
        return self._body_hash

    @property
    def environment_epoch(self) -> int:
        """The version of the environment the gateway served the request under."""
        return self._environment_epoch

    @property
    def report_url(self) -> str:
        """Where usage for this customer is reported, for work that outlives the request."""
        return self._report_url

    @property
    def principal(self) -> Principal | None:
        """The verified caller, or ``None`` when the request carried none."""
        return self._principal

    @property
    def signed_context(self) -> SignedContext | None:
        """The claims ``principal`` was derived from."""
        return self._signed_context

    @property
    def permissions(self) -> tuple[str, ...] | None:
        """The caller's permissions. ``None`` holds no permission."""
        if self._signed_context is None:
            return None
        return self._signed_context.permissions

    @property
    def unassigned_product_permissions(self) -> tuple[str, ...] | None:
        """The permissions the business allows by default for this request."""
        if self._signed_context is None:
            return None
        return self._signed_context.unassigned_product_permissions

    @property
    def roles(self) -> tuple[str, ...] | None:
        """The caller's role keys, for display and audit."""
        if self._signed_context is None:
            return None
        return self._signed_context.roles

    def __repr__(self) -> str:
        return f"<farthershore_backend.Context request_id={self.request_id!r}>"

    def report(self, *usage: Usage) -> ReportResult:
        """Record what the request used.

        Pass every measurement for the request in one call.

        While the response has not started, usage is attached to it as signed
        headers and no network call is made. After that, such as when
        streaming or from a thread that outlives the handler, it is delivered
        with one call to the platform. In async code use
        :meth:`report_async` for that case.

        Raises:
            UsageError: The usage is malformed.
            ReportError: The usage was well formed but not recorded.
        """
        return self._reporter.report(usage)

    def track(
        self,
        name: str,
        properties: Properties | None = None,
        *,
        at: datetime | int | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Record that something happened for this customer, for analytics.

        Events are for analytics only: they are never billed and need no
        declaration in the business::

            ctx.track("report.exported", {"format": "pdf", "pages": 12})

        This never raises, so it cannot break a request. An event that cannot
        be recorded is dropped, and a logged warning says why.

        The SDK sends the event to Farther Shore in the background. Your
        response never waits for it, and nothing about the response changes
        what becomes of the event. On a host that freezes your code once it
        has answered, call :meth:`Client.flush` in a ``finally`` before the
        handler returns.

        Args:
            name: What happened, in lowercase words joined by dots, such as
                ``"report.exported"``.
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
        self._reporter.record(name, properties, at=at, dedupe_key=dedupe_key)

    async def track_async(
        self,
        name: str,
        properties: Properties | None = None,
        *,
        at: datetime | int | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Like :meth:`track`, for code that awaits each call it makes.

        Neither waits for the platform, so either is safe on the event loop.
        """
        self._reporter.record(name, properties, at=at, dedupe_key=dedupe_key)

    def _cost(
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
        self._reporter.cost(
            category,
            provider=provider,
            model=model,
            quantities=quantities,
            amount=amount,
            currency=currency,
            at=at,
            dedupe_key=dedupe_key,
        )

    async def report_async(self, *usage: Usage) -> ReportResult:
        """Like :meth:`report`, without blocking the event loop."""
        step = self._reporter.prepare(usage)
        if isinstance(step, ReportResult):
            return step
        # The delivery runs to its end even if this task is cancelled.
        result: ReportResult = await asyncio.shield(
            asyncio.wrap_future(self._reporter.submit(step))
        )
        return result

    def meter_stream(self) -> StreamMeter:
        """Return the meter for a response produced over time.

        Add to it as output is produced. When the response ends, the
        middleware reports whatever was added and not yet reported, so a
        caller that disconnects mid-stream is still billed for what it
        received.

        A request has one meter: every call returns the same one.
        """
        with self._meter_lock:
            if self._meter is None:
                self._meter = StreamMeter(self._reporter, self._stream_warning)
                warning = self._stream_warning
            else:
                warning = None
            meter = self._meter
        if warning:
            _safe_warn(self._on_stream_warning, warning)
        return meter

    def finish(self) -> None:
        """Report stream usage that was added but never reported.

        The middleware calls it when the response ends. Call it yourself only
        when integrating a framework that has no adapter.

        It never blocks: once the response has started, delivery continues in
        the background and :meth:`Client.close` waits for it.
        """
        with self._meter_lock:
            meter = self._meter
        if meter is not None and not meter.ended:
            self._settle(meter, self._reporter.headers_open())
        self._reporter.finish()

    def discard(self) -> None:
        """Drop usage reported for a response that was never sent.

        The middleware calls it when a request fails before its response
        starts: the caller received nothing, so nothing is recorded. Usage
        reported later, by work that carries on, is delivered as usual.
        """
        with self._meter_lock:
            meter = self._meter
        dropped = self._reporter.discard()
        if meter is not None:
            dropped = meter.discard() or dropped
        if dropped and self._on_stream_warning:
            _safe_warn(
                self._on_stream_warning,
                "the request failed before its response started, so the usage it "
                "reported is not recorded",
            )


class CallerContext(Context):
    """A verified request that carries a caller.

    :func:`require_principal` returns one, and the FastAPI ``Caller``
    dependency resolves to one. It is a :class:`Context` whose
    ``principal`` and ``signed_context`` are never ``None``.
    """

    __slots__ = ()

    @property
    def principal(self) -> Principal:
        """The verified caller."""
        assert self._principal is not None
        return self._principal

    @property
    def signed_context(self) -> SignedContext:
        """The claims ``principal`` was derived from."""
        assert self._signed_context is not None
        return self._signed_context
