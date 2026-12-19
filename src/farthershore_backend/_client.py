"""The client: one per backend, shared by every request."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from types import TracebackType
from typing import Any

from . import _names, _verify
from ._background_usage import BackgroundUsageReports
from ._claims import principal_from_context
from ._context import CallerContext, Context
from ._delivery import PostStreamDelivery
from ._environments import EnvironmentSelector
from ._errors import FartherShoreError
from ._handlers import WebhookHandlers
from ._http import HTTPClient, HTTPRequest, PooledTransport
from ._nonce import AsyncNonceStore, MemoryNonceStore, NonceStore, RefreshLimiter
from ._options import check_options
from ._platform import (
    BOOTSTRAP_PATH,
    BootstrapClient,
    Config,
    JWKSClient,
    WouldBlock,
)
from ._routes import ReconcileResult, reconcile
from ._status import HealthReport, ReplayProtection
from ._stream_meter import StreamMeter
from ._usage import Measurement, Reporter, dumps
from ._verify import Checked, IncomingRequest
from ._version import __version__
from ._vocabulary import SECRET_KEY_ENV, ErrorCode, ReplayMode
from ._warnings import _active_warning, _safe_warn, _WarningWork
from ._webhook_store import WebhookResponse, WebhookStore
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
_NO_POST_STREAM = (
    "this route does not declare post-stream billing, so usage reported after the response "
    "starts is not recorded; add postStream: true to the route's metering"
)


class Client(WebhookHandlers, BackgroundUsageReports):
    """Verifies requests and reports usage for one backend.

    Create one at startup and share it: it is safe to use from many threads
    and tasks. Creating a client makes no network call. It loads its
    configuration on the first request; call :meth:`ready` at startup to load
    it eagerly and fail fast. Close it at shutdown, or use it as a context
    manager (``with`` or ``async with``), so usage still being delivered is
    not lost.

    Every option is a keyword. Only the secret key may come from the
    environment, and only when it is not passed.

    Args:
        secret_key: The backend's secret key. Defaults to the
            ``FS_SECRET_KEY`` environment variable.
        api_url: The Farther Shore API base URL.
        nonce_store: Where accepted request ids are remembered. The default
            is in memory, which protects a single process from replays. Use a
            shared store when running several replicas.
        webhook_secrets: Signing secrets for platform webhooks. By default
            they are read from the platform with the secret key.
        webhook_store: Where handled webhook deliveries are remembered, so a
            repeat is acknowledged without running its handler again. By
            default nothing is remembered and every delivery runs its handler.
        environments: Serve only these environments, built with
            :class:`EnvironmentSelector`. It can only narrow what the secret
            key serves, which is the default.
        instance_id: Names this process in the health status it reports.
        logger: Where the client writes warnings. Defaults to the
            ``farthershore_backend`` logger.
        http_client: The function that makes HTTP calls to the Farther Shore
            API. Defaults to the standard library's client with keep-alive.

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
        webhook_secrets: Sequence[str] | None = None,
        webhook_store: WebhookStore | None = None,
        environments: Iterable[EnvironmentSelector] | None = None,
        instance_id: str | None = None,
        logger: logging.Logger | None = None,
        http_client: HTTPClient | None = None,
    ) -> None:
        self._setup(
            secret_key=secret_key,
            api_url=api_url,
            nonce_store=nonce_store,
            webhook_secrets=webhook_secrets,
            webhook_store=webhook_store,
            environments=environments,
            instance_id=instance_id,
            logger=logger,
            http_client=http_client,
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
        webhook_secrets: Sequence[str] | None = None,
        webhook_store: WebhookStore | None = None,
        environments: Iterable[EnvironmentSelector] | None = None,
        instance_id: str | None = None,
        logger: logging.Logger | None = None,
        http_client: HTTPClient | None = None,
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
        )
        self._secret_key = secret_key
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

        hello: dict[str, str] = {"sdkVersion": __version__, "sdkLanguage": _SDK_LANGUAGE}
        if instance_id:
            hello["instanceId"] = instance_id
        self._bootstrap = BootstrapClient(
            secret_key=secret_key,
            endpoint=self._api_url + BOOTSTRAP_PATH,
            request_body=dumps(hello),
            transport=self._http,
            now=elapsed,
            environments=environments,
        )
        self._elapsed = elapsed
        self._jwks: JWKSClient | None = None
        self._delivery = PostStreamDelivery(
            api_url=self._api_url,
            transport=self._http,
            metering=lambda: self._bootstrap.get().metering,
            now=now,
            sleep=sleep,
        )
        self._jwks_lock = threading.Lock()
        self._webhooks = Receiver(
            secret_key=secret_key,
            api_url=self._api_url,
            transport=self._http,
            authorization=self._webhook_authorization,
            explicit_secrets=webhook_secrets,
            store=webhook_store,
            now=now,
            logger=self._logger,
        )

        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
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

    def ready(self, routes: Iterable[tuple[str, str]] | None = None) -> ReconcileResult | None:
        """Load the configuration and tell the platform this process is ready.

        Calling it is optional. It turns a bad secret key into a startup
        error instead of a failure on the first request.

        Pass the routes the app serves, as ``(method, path)`` pairs, to also
        compare them with the routes the business declares. A difference is
        reported to the platform, where it shows up before a customer hits a
        route that is declared but not served. The framework integrations
        have a ``routes(app)`` helper that lists them. The comparison never
        raises and never stops the app from starting.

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
                routes,
                backend_id=config.backend_id,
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
        """Wait for usage still being delivered, then report this process as stopping.

        Call it after the server has stopped accepting requests. Returns
        ``False`` when ``timeout`` seconds passed with deliveries still in
        flight.
        """
        with self._executor_lock:
            pending = set(self._pending)
            if _active_warning() is None:
                pending.update(self._warning_pending)
            executor, self._executor = self._executor, None
            already_closed, self._closed = self._closed, True
        _, unfinished = wait(pending, timeout=timeout)
        if executor is not None:
            executor.shutdown(wait=False)
        if not already_closed:
            self._report_health(_STOPPING)
        if self._owned_http is not None:
            self._owned_http.close()
        return not unfinished

    async def close_async(self, timeout: float | None = _CLOSE_TIMEOUT) -> bool:
        """Like :meth:`close`, without blocking the event loop."""
        return await asyncio.to_thread(self.close, timeout)

    def _report_health(self, status: str) -> None:
        payload = {"status": status}
        if self._instance_id:
            payload["instanceId"] = self._instance_id
        try:
            self._http(
                HTTPRequest(
                    method=_names.METHOD_POST,
                    url=self._api_url + _HEALTH_PATH,
                    headers={
                        _names.HEADER_AUTHORIZATION: _names.BEARER + self._secret_key,
                        _names.HEADER_CONTENT_TYPE: _names.JSON,
                    },
                    body=dumps(payload),
                    timeout=_HEALTH_TIMEOUT,
                )
            )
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
        config, checked = self._check(request, blocking=True)
        self._consume(self._seen(checked.request_id))
        return self._complete(request, config, checked)

    async def verify_request_async(self, request: IncomingRequest) -> Context:
        """Like :meth:`verify_request`, without blocking the event loop.

        Once configuration and keys are cached it runs inline and makes no
        network call. Loading or refreshing them happens in a worker thread.
        """
        if request.body is not None and len(request.body) > _INLINE_BODY_BYTES:
            config, checked = await asyncio.to_thread(self._check, request, True)
        else:
            try:
                config, checked = self._check(request, blocking=False)
            except WouldBlock:
                await self._warm(request.headers.get(_names.HEADER_KEY_ID))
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
        self._consume(seen)
        return self._complete(request, config, checked)

    async def _warm(self, kid: str | None) -> None:
        """Load the configuration and keys once for every request waiting on them."""
        loop = asyncio.get_running_loop()
        warming = self._warming.get(loop)
        if warming is None:

            def load() -> None:
                # A failure is reported by the check that follows, per request.
                with contextlib.suppress(FartherShoreError):
                    config = self._bootstrap.get()
                    if kid:
                        self._keys(config).get_key(kid)

            warming = loop.run_in_executor(None, load)
            self._warming[loop] = warming
            warming.add_done_callback(lambda _: self._warming.pop(loop, None))
        await asyncio.shield(warming)

    def _keys(self, config: Config) -> JWKSClient:
        with self._jwks_lock:
            if self._jwks is None:
                self._jwks = JWKSClient(
                    url=config.jwks_url, transport=self._http, now=self._elapsed
                )
            return self._jwks

    def _check(self, request: IncomingRequest, blocking: bool) -> tuple[Config, Checked]:
        # Refuse malformed platform headers before loading configuration.
        signed = _verify.read_headers(request.headers)
        _verify.check_age(signed.timestamp, self._now())
        config = self._bootstrap.get(blocking=blocking)
        keys = self._keys(config)
        checked = _verify.check(
            request,
            signed,
            config=config,
            key_for=lambda kid: keys.get_key(kid, blocking=blocking),
            refresh=self._bootstrap.refresh,
            limiter=self._limiter,
            age_seconds=self._bootstrap.age_seconds,
            now=self._now(),
            logger=self._logger,
            blocking=blocking,
        )
        return config, checked

    def _seen(self, request_id: str) -> bool | Exception:
        try:
            return self._nonces.check_and_remember(request_id)  # type: ignore[return-value]
        except Exception as error:
            return error

    @staticmethod
    def _consume(seen: object) -> None:
        # Consume the request id last so earlier refusals can be retried.
        if isinstance(seen, Exception):
            raise FartherShoreError(
                ErrorCode.REPLAYED_NONCE,
                "replay store is unavailable, refusing the request rather than skipping "
                f"one-time-use enforcement: {seen}",
            )
        if seen is not False:
            raise FartherShoreError(
                ErrorCode.REPLAYED_NONCE,
                f"{_names.HEADER_REQUEST_ID} has already been seen (replay)",
            )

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
            signed_at=datetime.fromtimestamp(checked.timestamp, tz=timezone.utc),
            body_hash=checked.body_hash,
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

    def _submit(self, work: Callable[[], Any]) -> Future[Any]:
        """Run work that calls the platform in the background, and track it."""
        warning_work = _WarningWork(work)

        def settled(finished: Future[Any]) -> None:
            self._forget(finished)
            warning_work.emit()
            with self._executor_lock:
                self._warning_pending.discard(warning_work.done)

        future: Future[Any] | None = None
        with self._executor_lock:
            if not self._closed:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=4, thread_name_prefix="farthershore"
                    )
                future = self._executor.submit(warning_work.run)
                self._pending.add(future)
                self._warning_pending.add(warning_work.done)
        if future is not None:
            future.add_done_callback(settled)
            return future
        late = ThreadPoolExecutor(max_workers=1, thread_name_prefix="farthershore-late")
        try:
            future = late.submit(warning_work.run)
            future.add_done_callback(settled)
            return future
        finally:
            late.shutdown(wait=False)

    def _forget(self, future: Future[Any]) -> None:
        with self._executor_lock:
            self._pending.discard(future)

    def handle_webhook(
        self, method: str, headers: Mapping[str, str], body: bytes
    ) -> WebhookResponse:
        """Answer a request for the webhook path.

        The middleware calls it. Call it yourself only when integrating a
        framework that has no adapter.
        """
        return self._webhooks.handle(method, headers, body)

    async def handle_webhook_async(
        self, method: str, headers: Mapping[str, str], body: bytes
    ) -> WebhookResponse:
        """Like :meth:`handle_webhook`, without blocking the event loop."""
        return await self._webhooks.handle_async(method, headers, body)

    def _webhook_authorization(self, environment_id: str | None) -> Authorization:
        config = self._bootstrap.get()
        if config.environment(environment_id) is None and self._limiter.try_acquire(
            f"webhook-environment:{environment_id}"
        ):
            config = self._bootstrap.refresh()
        return Authorization.of(config)
