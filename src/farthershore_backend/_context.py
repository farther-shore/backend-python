from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from datetime import datetime

from ._claims import Principal, SignedContext
from ._platform import Environment
from ._usage import Reporter, ReportResult, StreamMeter, Usage


class Context:
    """A request the gateway signed and this SDK verified.

    It says who the caller is and reports what the request used. The
    middleware attaches one to every request it lets through. It can be
    handed to a thread or task that outlives the handler, to report usage for
    work finished later.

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
        principal: The verified caller, or ``None`` when the request carried
            none. :func:`require_principal` refuses such a request.
        permissions: The caller's permissions. ``None`` means the request
            carried no permission set, which holds no permission. Check them
            with :func:`has_permission` and :func:`require_permission`.
        unassigned_product_permissions: The permissions the business allows
            by default for this request.
        roles: The caller's role keys, for display and audit.
        signed_context: The claims ``principal`` was derived from.
    """

    __slots__ = (
        "_meter",
        "_meter_lock",
        "_on_stream_warning",
        "_reporter",
        "_settle",
        "_stream_warning",
        "backend_id",
        "body_hash",
        "business_id",
        "environment",
        "permissions",
        "policy_version",
        "principal",
        "request_id",
        "roles",
        "route_id",
        "signed_at",
        "signed_context",
        "unassigned_product_permissions",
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
        principal: Principal | None,
        signed_context: SignedContext | None,
        reporter: Reporter,
        settle: Callable[[StreamMeter, bool], None],
        stream_warning: str | None = None,
        on_stream_warning: Callable[[str], None] | None = None,
    ) -> None:
        self.environment = environment
        self.request_id = request_id
        self.business_id = business_id
        self.backend_id = backend_id
        self.route_id = route_id
        self.policy_version = policy_version
        self.signed_at = signed_at
        self.body_hash = body_hash
        self.principal = principal
        self.signed_context = signed_context
        self.permissions = signed_context.permissions if signed_context else None
        self.unassigned_product_permissions = (
            signed_context.unassigned_product_permissions if signed_context else None
        )
        self.roles = signed_context.roles if signed_context else None
        self._reporter = reporter
        self._settle = settle
        self._stream_warning = stream_warning
        self._on_stream_warning = on_stream_warning
        self._meter_lock = threading.Lock()
        self._meter: StreamMeter | None = None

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
                if self._stream_warning and self._on_stream_warning:
                    self._on_stream_warning(self._stream_warning)
            return self._meter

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
            self._on_stream_warning(
                "the request failed before its response started, so the usage it "
                "reported is not recorded"
            )
