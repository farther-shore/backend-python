"""The client: one per backend, shared by every request."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

from . import _names, _signing, _verify
from ._base_path import check_base_path, without_base_path
from ._claims import principal_from_context
from ._context import CallerContext, Context
from ._delivery import PostStreamDelivery
from ._environments import EnvironmentSelector, check_backend, selector_from
from ._errors import FartherShoreError
from ._events_report import EventReports
from ._handlers import WebhookHandlers
from ._http import HTTPClient, HTTPRequest, PooledTransport
from ._nonce import AsyncNonceStore, MemoryNonceStore, NonceStore, RefreshLimiter
from ._options import check_options
from ._platform import BOOTSTRAP_PATH, BootstrapClient, Config, WouldBlock
from ._routes import ReconcileResult, reconcile
from ._signature_checks import SignatureChecks
from ._status import HealthReport, ReplayProtection
from ._stream_meter import StreamMeter
from ._usage import Measurement, Reporter, dumps
from ._verify import Checked, IncomingRequest
from ._version import __version__
from ._vocabulary import SECRET_KEY_ENV, ErrorCode, ReplayMode
from ._warnings import _active_warning, _safe_warn, _WarningWork
from ._webhook_store import WebhookStore
from ._webhooks import Authorization, Receiver

DEFAULT_API_URL = "https://core.farthershore.com"
_HEALTH_PATH = "/v1/runtime/health"
_DRIFT_PATH = "/v1/runtime/drift"
_SDK_LANGUAGE = "python"
# The health statuses a process reports.
_READY = "ready"
_STOPPING = "stopping"
# Hashing a larger body takes long enough to be worth a worker thread.
_INLINE_BODY_BYTES = 256 * 1024
_HEALTH_TIMEOUT = 5.0
_CLOSE_TIMEOUT = 30.0
# The names of the threads that deliver usage, and of those that send events.
# Events have their own, so that analytics never queues in front of billed usage.
_USAGE_THREADS = "farthershore"
_EVENT_THREADS = "farthershore-events"
_NO_POST_STREAM = (
    "this route does not declare post-stream billing, so usage reported after the response "
    "starts is not recorded; add postStream: true to the route's metering"
)


class Client(WebhookHandlers, EventReports, SignatureChecks):
    """Verifies requests, reports usage and tracks events for one backend.

    Create one at startup and share it: it is safe to use from many threads
    and tasks. Creating a client makes no network call. It loads its
    configuration on the first request; call :meth:`ready` at startup to load
    it eagerly and fail fast. Close it at shutdown, or use it as a context
    manager (``with`` or ``async with``), so usage and events still being
    delivered are not lost.

    Every option is a keyword. Only the secret key may come from the
    environment, and only when it is not passed.

    Args:
        secret_key: The backend's secret key. Defaults to the
            ``FS_SECRET_KEY`` environment variable.
        api_url: The Farther Shore API base URL.
        nonce_store: Where accepted request ids are remembered. The default
            is in memory, which protects a single process from replays. Use a
            shared store when running several replicas.
        backend: The slug or id of the one backend this process is. Pass it
            with ``environment``. By default the secret key decides.
        environment: The one environment this process serves:
            :func:`production`, :func:`preview`, or its name as a string. It
            can only narrow what the secret key serves, which is the default.
        base_path: The path of this backend's origin, when it has one and your
            host passes it on: ``"/api"`` for a backend bound at
            ``https://example.com/api``. The gateway signs the path your
            customer called, so the prefix is removed before a signature is
            checked, a webhook recognised or routes compared. Write it as it
            appears in the URL, percent-encoded: ``"/caf%C3%A9"``, not
            ``"/café"``. Leave it out when your host already removes the
            prefix. ``uvicorn --root-path /api`` puts the prefix back on the
            path, so set it there even though your proxy removed it.
        webhook_store: Where handled webhook deliveries are remembered, so a
            repeat is acknowledged without running its handler again. By
            default nothing is remembered and every delivery runs its handler.
        instance_id: Names this process in the health status it reports.
        logger: Where the client writes warnings. Defaults to the
            ``farthershore_backend`` logger.
        http_client: The function that makes HTTP calls to the Farther Shore
            API. Defaults to the standard library's client with keep-alive.
        trusted_roots: The platform roots whose signatures are trusted.
            Defaults to :data:`PINNED_PLATFORM_ROOTS`. Only a test passes its
            own, and :meth:`FakePlatform.client` does that for you.

    Raises:
        FartherShoreError: ``missing_token`` when there is no secret key,
            ``invalid_token`` when it is not a backend secret key.
        ConfigurationError: Another option cannot be honoured.
    """

    def __init__(
        self,
        *,
        secret_key: str | None = None,
        api_url: str = DEFAULT_API_URL,
        nonce_store: NonceStore | AsyncNonceStore | None = None,
        backend: str | None = None,
        environment: EnvironmentSelector | str | None = None,
        base_path: str | None = None,
        webhook_store: WebhookStore | None = None,
        instance_id: str | None = None,
        logger: logging.Logger | None = None,
        http_client: HTTPClient | None = None,
        trusted_roots: Sequence[_signing.PlatformRoot] | None = None,
    ) -> None:
        self._setup(
            secret_key=secret_key,
            api_url=api_url,
            nonce_store=nonce_store,
            backend=backend,
            environment=environment,
            base_path=base_path,
            webhook_store=webhook_store,
            instance_id=instance_id,
            logger=logger,
            http_client=http_client,
            trusted_roots=trusted_roots,
            now=time.time,
            sleep=time.sleep,
        )

    @classmethod
    def _with_clock(
        cls, *, now: Callable[[], float], sleep: Callable[[float], None], **options: Any
    ) -> Client:
        """Build a client on a test clock. Not public API."""
        client = cls.__new__(cls)
        client._setup(now=now, sleep=sleep, **options)
        return client

    def _setup(
        self,
        *,
        now: Callable[[], float],
        sleep: Callable[[float], None],
        secret_key: str | None = None,
        api_url: str = DEFAULT_API_URL,
        nonce_store: NonceStore | AsyncNonceStore | None = None,
        backend: str | None = None,
        environment: EnvironmentSelector | str | None = None,
        base_path: str | None = None,
        webhook_store: WebhookStore | None = None,
        instance_id: str | None = None,
        logger: logging.Logger | None = None,
        http_client: HTTPClient | None = None,
        trusted_roots: Sequence[_signing.PlatformRoot] | None = None,
    ) -> None:
        if secret_key is None:
            secret_key = os.environ.get(SECRET_KEY_ENV, "")
        check_options(
            secret_key=secret_key,
            api_url=api_url,
            nonce_store=nonce_store,
            instance_id=instance_id,
            logger=logger,
            http_client=http_client,
            trusted_roots=trusted_roots,
        )
        selector = selector_from(environment)
        backend = check_backend(backend, selector)
        self._base_path = check_base_path(base_path)
        self._secret_key = secret_key
        self._key_id = _signing.secret_key_id(secret_key)
        if trusted_roots is None:
            trusted_roots = _signing.PINNED_PLATFORM_ROOTS
        self._roots = tuple(trusted_roots)
        self._api_url = api_url.rstrip("/")
        self._instance_id = instance_id
        if logger is None:
            logger = logging.getLogger(_names.LOGGER)
        self._logger = logger
        self._owned_http: PooledTransport | None = None
        if http_client is None:
            self._owned_http = PooledTransport()
            http_client = self._owned_http
        self._http: HTTPClient = http_client
        self._now = now
        self._sleep = sleep
        # Cache ages are measured on a clock that never steps backwards.
        elapsed = now
        if now is time.time:
            elapsed = time.monotonic
        self._shared_nonces = nonce_store is not None
        if nonce_store is None:
            nonce_store = MemoryNonceStore(clock=elapsed)
        self._nonces: NonceStore | AsyncNonceStore = nonce_store
        self._async_nonces = inspect.iscoroutinefunction(self._nonces.check_and_remember)
        self._limiter = RefreshLimiter(clock=elapsed)

        hello: dict[str, Any] = {"sdkVersion": __version__, "sdkLanguage": _SDK_LANGUAGE}
        if instance_id:
            hello["instanceId"] = instance_id
        if backend is not None and selector is not None:
            hello["target"] = {"backend": backend, "environment": selector.target}
        self._bootstrap = BootstrapClient(
            secret_key=secret_key,
            endpoint=self._api_url + BOOTSTRAP_PATH,
            request_body=dumps(hello),
            transport=self._http,
            now=elapsed,
            selector=selector,
            targeted="target" in hello,
        )
        self._delivery = PostStreamDelivery(
            api_url=self._api_url,
            transport=self._http,
            metering=lambda: self._bootstrap.get().metering,
            now=now,
            sleep=sleep,
        )
        self._webhooks = Receiver(
            key_id=self._key_id,
            roots=self._roots,
            authorization=self._webhook_authorization,
            store=webhook_store,
            now=now,
            logger=self._logger,
        )

        self._executor_lock = threading.Lock()
        self._executors: dict[str, ThreadPoolExecutor] = {}
        self._pending: set[Future[Any]] = set()
        self._warning_pending: set[Future[None]] = set()
        self._closed = False
        self._warming: dict[asyncio.AbstractEventLoop, asyncio.Future[None]] = {}

    def __enter__(self) -> Client:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close_async()

    def __repr__(self) -> str:
        return f"<farthershore_backend.Client api_url={self._api_url!r}>"

    def public_path(self, path: str) -> str:
        """Return the path your customer called, for a path your app received.

        It is the same path without the prefix ``base_path`` names. An adapter
        compares it with ``WEBHOOK_PATH``. Pass :meth:`verify_request` the path
        as received; it does this itself.
        """
        return without_base_path(self._base_path, path)

    def ready(self, routes: Iterable[tuple[str, str]] | None = None) -> ReconcileResult | None:
        """Load the configuration and tell the platform this process is ready.

        Calling it is optional. It turns a bad secret key into a startup
        error instead of a failure on the first request.

        Pass the routes the app serves, as ``(method, path)`` pairs, to also
        compare them with the routes the business declares. The platform
        records a difference and does nothing else with it, so check or log
        the result's ``in_sync``. The framework integrations have a
        ``routes(app)`` helper that lists them. The comparison never raises
        and never stops the app from starting.

        Returns:
            What the comparison found, or ``None`` when no routes were given.

        Raises:
            FartherShoreError: The configuration could not be loaded.
        """
        config = self._bootstrap.get()
        warning = None
        try:
            if routes is None:
                return None
            return reconcile(
                [(method, self.public_path(path)) for method, path in routes],
                backend_id=config.identity.backend_id,
                surface_hash=config.surface_hash,
                lock_version=config.lock_version,
                pending={(r.method.upper(), r.path): r.id for r in config.routes if r.pending},
                confirm=lambda body: self._post_report(_HEALTH_PATH, body),
                report_drift=lambda body: self._post_report(_DRIFT_PATH, body),
            )
        except Exception as error:
            warning = error
            return None
        finally:
            if not self._closed:
                self._report_health(_READY)
            if warning is not None:
                _safe_warn(
                    self._logger.warning, "the route comparison could not complete: %s", warning
                )

    async def ready_async(
        self, routes: Iterable[tuple[str, str]] | None = None
    ) -> ReconcileResult | None:
        """Like :meth:`ready`, without blocking the event loop."""
        return await asyncio.to_thread(self.ready, routes)

    @property
    def is_ready(self) -> bool:
        """Whether the configuration has been loaded.

        It never makes a network call, so it is safe to serve from a
        readiness endpoint. A client that is not ready loads its
        configuration on the next request.
        """
        return self._bootstrap.peek() is not None

    def health(self) -> HealthReport:
        """Describe the client's state, without making a network call."""
        config = self._bootstrap.peek()
        return HealthReport(
            secret_key=True,
            bootstrap=config is not None,
            verification=config is not None,
            metering=config is not None and config.metering.enabled,
        )

    @property
    def replay_protection(self) -> ReplayProtection:
        """How far replay protection reaches in this deployment.

        Log it at startup, or assert on it in a smoke test, so running
        several replicas on the in-memory store is never a surprise.
        """
        if self._shared_nonces:
            return ReplayProtection(mode=ReplayMode.SHARED, cross_replica=True)
        return ReplayProtection(mode=ReplayMode.SINGLE_INSTANCE, cross_replica=False)

    def _post_report(self, path: str, body: dict[str, Any]) -> None:
        response = self._http(
            HTTPRequest(
                method=_names.METHOD_POST,
                url=self._api_url + path,
                headers={
                    _names.HEADER_AUTHORIZATION: _names.BEARER + self._secret_key,
                    _names.HEADER_CONTENT_TYPE: _names.JSON,
                },
                body=dumps(body),
                timeout=_HEALTH_TIMEOUT,
            )
        )
        if not 200 <= response.status <= 299:
            raise OSError(f"the platform answered {path} with HTTP {response.status}")

    def close(self, timeout: float | None = _CLOSE_TIMEOUT) -> bool:
        """Wait for usage and events still being delivered, then report this process as stopping.

        Call it after the server has stopped accepting requests. Returns
        ``False`` when ``timeout`` seconds passed with deliveries still in
        flight.
        """
        with self._executor_lock:
            executors, self._executors = self._executors, {}
            already_closed, self._closed = self._closed, True
        started = time.monotonic()
        # A send may start while this waits, so look again until none is left.
        while pending := self._in_flight_now():
            left = timeout
            if timeout is not None:
                left = max(0.0, timeout - (time.monotonic() - started))
            if wait(pending, timeout=left).not_done:
                break
        for executor in executors.values():
            executor.shutdown(wait=False)
        if not already_closed:
            self._report_health(_STOPPING)
        if self._owned_http is not None:
            self._owned_http.close()
        return not pending

    async def close_async(self, timeout: float | None = _CLOSE_TIMEOUT) -> bool:
        """Like :meth:`close`, without blocking the event loop."""
        return await asyncio.to_thread(self.close, timeout)

    def flush(self, timeout: float | None = _CLOSE_TIMEOUT) -> bool:
        """Wait for usage and tracked events still being delivered, and leave the client open.

        Call it in a ``finally`` before a handler returns on a host that
        freezes your code once it has answered. It waits for what is in
        flight when it is called, and for no response, so it is safe inside
        a handler. Returns ``False`` when ``timeout`` seconds passed with
        deliveries still in flight.
        """
        return not wait(self._in_flight_now(), timeout=timeout).not_done

    def _in_flight_now(self) -> set[Future[Any]]:
        with self._executor_lock:
            sends = set(self._pending)
            if _active_warning() is None:
                sends |= self._warning_pending
        return {send for send in sends if not send.done()}

    async def flush_async(self, timeout: float | None = _CLOSE_TIMEOUT) -> bool:
        """Like :meth:`flush`, without blocking the event loop."""
        return await asyncio.to_thread(self.flush, timeout)

    def _report_health(self, status: str) -> None:
        payload: dict[str, Any] = {"status": status}
        if self._instance_id:
            payload["instanceId"] = self._instance_id
        try:
            self._post_report(_HEALTH_PATH, payload)
        except Exception as error:
            _safe_warn(self._logger.debug, "health status %r was not reported: %s", status, error)

    def verify_request(self, request: IncomingRequest) -> Context:
        """Verify that a request was signed by the gateway.

        The request must also be unchanged and not replayed. Every failure
        raises: there is no way for an unverified request to produce a
        :class:`Context`. Most backends use a middleware, which calls this
        for you.

        Raises:
            FartherShoreError: The request is refused. ``code`` says why.
        """
        if self._async_nonces:
            raise TypeError("an async nonce store needs verify_request_async")
        request = self._public(request)
        config, checked = self._check(request, blocking=True)
        _verify.consume(self._seen(checked.request_id))
        return self._complete(request, config, checked)

    async def verify_request_async(self, request: IncomingRequest) -> Context:
        """Like :meth:`verify_request`, without blocking the event loop.

        Once the configuration is cached it runs inline and makes no network
        call. Loading or refreshing it happens in a worker thread.
        """
        request = self._public(request)
        if request.body is not None and len(request.body) > _INLINE_BODY_BYTES:
            config, checked = await asyncio.to_thread(self._check, request, True)
        else:
            try:
                config, checked = self._check(request, blocking=False)
            except WouldBlock:
                await self._warm()
                try:
                    config, checked = self._check(request, blocking=False)
                except WouldBlock:
                    config, checked = await asyncio.to_thread(self._check, request, True)
        store = self._nonces
        try:
            if self._async_nonces:
                seen = await store.check_and_remember(checked.request_id)  # type: ignore[misc]
            elif isinstance(store, MemoryNonceStore):
                seen = store.check_and_remember(checked.request_id)
            else:
                seen = await asyncio.to_thread(store.check_and_remember, checked.request_id)
        except Exception as error:
            seen = error
        _verify.consume(seen)
        return self._complete(request, config, checked)

    def _check(self, request: IncomingRequest, blocking: bool) -> tuple[Config, Checked]:
        # Refuse malformed platform headers before loading configuration.
        signed = _verify.read_headers(request.headers)
        config = self._bootstrap.get(blocking=blocking)
        checked = _verify.check(
            request,
            signed,
            config=config,
            key_id=self._key_id,
            roots=self._roots,
            refresh=self._bootstrap.refresh,
            limiter=self._limiter,
            age_seconds=self._bootstrap.age_seconds,
            now=self._now(),
            logger=self._logger,
            blocking=blocking,
            proven=request.proof is not None and request.proof.covers(self, request, signed),
        )
        return config, checked

    def _seen(self, request_id: str) -> bool | Exception:
        try:
            return self._nonces.check_and_remember(request_id)  # type: ignore[return-value]
        except Exception as error:
            return error

    def _complete(self, request: IncomingRequest, config: Config, checked: Checked) -> Context:
        principal = None
        if checked.signed is not None:
            principal = principal_from_context(checked.signed)
            if principal is None:
                raise FartherShoreError(
                    ErrorCode.CONTEXT_UNVERIFIED,
                    "x-fs-context carried an invalid or incomplete caller identity",
                )
        post_stream_routes = config.metering.post_stream_route_ids
        warning = None
        if post_stream_routes is not None and checked.route_id not in post_stream_routes:
            warning = _NO_POST_STREAM
        context: Context
        # Empty when the request names no customer: it has none to record an event for.
        subscriber_id = ""
        if checked.signed is not None:
            subscriber_id = checked.signed.subscriber_id

        def deliver(measurements: list[Measurement], units: dict[str, str] | None) -> None:
            self._delivery.deliver(context, measurements, units)

        kind: type[Context] = Context
        if principal is not None:
            kind = CallerContext
        context = kind(
            environment=checked.environment,
            request_id=checked.request_id,
            business_id=checked.business_id,
            backend_id=checked.backend_id,
            route_id=checked.route_id,
            policy_version=checked.policy_version,
            signed_at=datetime.fromtimestamp(checked.timestamp, tz=UTC),
            body_hash=checked.body_hash,
            environment_epoch=checked.environment_epoch,
            report_url=checked.report_url,
            principal=principal,
            signed_context=checked.signed,
            reporter=Reporter(
                secret_key=self._secret_key,
                method=request.method,
                path=request.path,
                response=request.response,
                deliver=deliver,
                submit=self._submit,
                on_warn=self._logger.warning,
                submit_event=self._submit_event,
                post_events=lambda events: self._send_request_events(context, events),
                subscriber_id=subscriber_id,
            ),
            settle=self._settle,
            stream_warning=warning,
            on_stream_warning=lambda message: _safe_warn(
                self._logger.warning,
                "%s (route %s, request %s)",
                message,
                checked.route_id,
                checked.request_id,
            ),
        )
        return context

    def _settle(self, meter: StreamMeter, headers_open: bool) -> None:
        """Report unreported stream usage once a response has ended.

        With the response headers still open it is immediate and makes no
        network call. Otherwise delivery continues in the background so the
        response is not held open, and :meth:`close` waits for it.
        """

        def run() -> None:
            try:
                meter.end()
            except Exception as error:
                if not meter._reporter.owns_failure(error):
                    code = None
                    if isinstance(error, FartherShoreError):
                        code = error.code
                    _safe_warn(
                        self._logger.warning,
                        "stream usage was not recorded: %s",
                        code or "not_recorded",
                    )

        if headers_open:
            run()
        else:
            self._submit(run)

    def _submit_event(self, work: Callable[[], Any]) -> Future[Any]:
        """Like :meth:`_submit`, on threads of their own: an event never delays usage."""
        return self._submit(work, _EVENT_THREADS)

    def _submit(self, work: Callable[[], Any], threads: str = _USAGE_THREADS) -> Future[Any]:
        """Run work that calls the platform in the background, and track it."""
        warning_work = _WarningWork(work)

        def settled(finished: Future[Any]) -> None:
            with self._executor_lock:
                self._pending.discard(finished)
            warning_work.emit()
            with self._executor_lock:
                self._warning_pending.discard(warning_work.done)

        late: ThreadPoolExecutor | None = None
        with self._executor_lock:
            executor = self._executors.get(threads)
            if self._closed:
                # A closed client keeps no threads: this send gets one that ends with it.
                executor = late = ThreadPoolExecutor(1, thread_name_prefix="farthershore-late")
            elif executor is None:
                executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix=threads)
                self._executors[threads] = executor
            try:
                future = executor.submit(warning_work.run)
            finally:
                if late is not None:
                    late.shutdown(wait=False)
            self._pending.add(future)
            self._warning_pending.add(warning_work.done)
        future.add_done_callback(settled)
        return future

    def _webhook_authorization(self, environment_id: str | None) -> Authorization:
        config = self._bootstrap.get()
        if (
            config.environment(environment_id) is None
            and not config.identity.exact
            and self._limiter.try_acquire(f"webhook-environment:{environment_id}")
        ):
            config = self._bootstrap.refresh()
        return Authorization.of(config)
