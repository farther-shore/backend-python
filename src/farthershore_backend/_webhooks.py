"""The receiver that answers platform webhooks for one client."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, Union

from . import _wire
from ._errors import Code, FartherShoreError
from ._http import HTTPRequest, Transport
from ._platform import Accepts, Config, Environment, EnvironmentKind, Flight
from ._values import Value
from ._webhook_events import (
    DATA_FIELDS,
    TEST_EVENT,
    EventType,
    WebhookEvent,
    envelope_valid,
    parse_label,
)
from ._webhook_signing import (
    EVENT_HEADER,
    SECRET_PREFIX,
    TOLERANCE_SECONDS,
    WebhookDelivery,
    WebhookVerificationError,
    WebhookVerificationReason,
    lower,
    matching_secrets,
    secret_key_bytes,
    sign_webhook,
    signed_fields,
    verify_webhook,
)

__all__ = [
    "EVENT_HEADER",
    "MAX_BODY_BYTES",
    "SECRET_PREFIX",
    "WEBHOOK_PATH",
    "Authorization",
    "EventType",
    "Receiver",
    "WebhookClaim",
    "WebhookClaimState",
    "WebhookDelivery",
    "WebhookEvent",
    "WebhookHandler",
    "WebhookResponse",
    "WebhookStore",
    "WebhookVerificationError",
    "WebhookVerificationReason",
    "secret_key_bytes",
    "sign_webhook",
    "verify_webhook",
]

WEBHOOK_PATH = "/_fs/webhooks"
MAX_BODY_BYTES = 1024 * 1024

_SECRETS_PATH = "/v1/runtime/webhook-secrets"
_SECRETS_TIMEOUT = 5.0
_SECRETS_MAX_CACHE = 300.0
_SECRETS_FORCED_REFRESH = 10.0
_SECRETS_FAILURE_BACKOFF = 5.0
_SCOPE = re.compile(r"(all|production|non-production|kind:[^:]+|env:.+)", re.DOTALL)


@dataclass(frozen=True)
class WebhookResponse:
    """The answer to a request for the webhook path."""

    status: int
    body: Mapping[str, Any]
    headers: Mapping[str, str] = field(default_factory=dict)


WebhookHandler = Callable[[WebhookEvent[Any]], Union[Awaitable[None], None]]


class WebhookClaimState(Value):
    """What a :class:`WebhookStore` knows about a delivery id."""

    FRESH = "fresh"
    """Unseen: the caller now holds its lease and runs the handler."""
    IN_FLIGHT = "in_flight"
    """Another delivery of the same id is still being handled."""
    PROCESSED = "processed"
    """Already handled."""
    SATURATED = "saturated"
    """The store cannot keep the id: run the handler without a lease."""


@dataclass(frozen=True)
class WebhookClaim:
    """The answer of :meth:`WebhookStore.claim`.

    Attributes:
        state: What the store knows about the delivery id.
        token: Identifies a :attr:`WebhookClaimState.FRESH` lease, so a late
            ``settle`` cannot act on a lease that has since been claimed again.
    """

    state: WebhookClaimState
    token: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, WebhookClaimState):
            raise TypeError("state must be a WebhookClaimState")


class WebhookStore(Protocol):
    """Remembers handled webhook deliveries, so a repeat is not handled twice.

    The platform delivers at least once, and the SDK keeps nothing between
    deliveries, so by default every verified delivery runs its handler. Back
    this with your database or Redis and pass it to :class:`Client` to have
    repeats acknowledged without running the handler again, across every
    worker process and replica. Both methods may be plain functions or
    coroutine functions.
    """

    def claim(self, delivery_id: str) -> WebhookClaim | Awaitable[WebhookClaim]:
        """Atomically take the lease on a delivery id, or say why not.

        Give an in-flight lease a short expiry, so the id can be claimed
        again if the process handling it dies.
        """
        ...

    def settle(self, delivery_id: str, token: str, processed: bool) -> Awaitable[None] | None:
        """Resolve a fresh lease, if ``token`` still identifies it.

        With ``processed`` true the id is kept, so later repeats are
        recognised; otherwise the lease is dropped, so the platform's retry
        runs the handler again.
        """
        ...


@dataclass(frozen=True)
class _Routed:
    event: WebhookEvent[Any]
    handler: WebhookHandler | None
    kind: str


def _every_environment(_label: Environment) -> bool:
    return True


@dataclass(frozen=True)
class Authorization:
    """What this secret key may receive events for."""

    business_id: str
    scope: str
    environments: tuple[Environment, ...]
    accepts: Accepts
    serves: Callable[[Environment], bool] = field(default=_every_environment)

    @classmethod
    def of(cls, config: Config) -> Authorization:
        return cls(
            business_id=config.business_id,
            scope=config.scope,
            environments=config.environments,
            accepts=config.accepts,
            serves=config.serves,
        )


@dataclass(frozen=True)
class _Secret:
    secret: str
    scope: str = ""
    environment_ids: tuple[str | None, ...] = ()


def _rejected(status: int, reason: str) -> WebhookResponse:
    return WebhookResponse(status=status, body={"error": reason})


class Receiver:
    """Answers the webhook path for one client.

    Signing secrets are read with the secret key and reused for at most five
    minutes. A signature that matches none of them refreshes them once, at
    most every ten seconds, so a rotated secret is picked up. Nothing is
    remembered between deliveries.
    """

    def __init__(
        self,
        *,
        secret_key: str,
        api_url: str,
        transport: Transport,
        authorization: Callable[[str | None], Authorization],
        explicit_secrets: Sequence[str] | None,
        store: WebhookStore | None,
        now: Callable[[], float],
        logger: logging.Logger,
    ) -> None:
        self._secret_key = secret_key
        self._api_url = api_url
        self._transport = transport
        self._authorization = authorization
        self._now = now
        self._logger = logger
        self._store = store
        self._explicit: list[_Secret] | None = None
        if explicit_secrets is not None:
            if not explicit_secrets:
                raise ValueError("webhook_secrets must name at least one signing secret")
            for secret in explicit_secrets:
                try:
                    secret_key_bytes(secret)
                except ValueError:
                    raise ValueError(
                        "a configured webhook signing secret is empty or malformed"
                    ) from None
            self._explicit = [_Secret(secret) for secret in explicit_secrets]
        self.handlers: dict[str, WebhookHandler] = {}
        self.on_unknown: WebhookHandler | None = None
        self._lock = threading.Lock()
        self._cached: tuple[dict[str, Any], float] | None = None
        self._last_forced = -math.inf
        self._failed: tuple[Exception, float] | None = None
        self._flight: Flight[dict[str, Any]] = Flight()

    def handle(self, method: str, headers: Mapping[str, str], body: bytes) -> WebhookResponse:
        routed = self._prepare(method, headers, body)
        if isinstance(routed, WebhookResponse):
            return routed
        event, store, token = routed.event, self._store, None
        if store is not None:
            try:
                claim = _run(store.claim, event.id)
            except Exception:
                return self._store_unavailable(event)
            answered = self._answer_claim(claim, event)
            if isinstance(answered, WebhookResponse):
                return answered
            token = answered
        try:
            if routed.handler is not None:
                _run(routed.handler, event)
        except Exception:
            self._settle(event, token, False)
            return self._handler_failed(event)
        self._settle(event, token, True)
        return _acknowledged(routed.kind, event.id)

    async def handle_async(
        self, method: str, headers: Mapping[str, str], body: bytes
    ) -> WebhookResponse:
        routed = await asyncio.to_thread(self._prepare, method, headers, body)
        if isinstance(routed, WebhookResponse):
            return routed
        event, store, token = routed.event, self._store, None
        if store is not None:
            try:
                claim = await _run_async(store.claim, event.id)
            except Exception:
                return self._store_unavailable(event)
            answered = self._answer_claim(claim, event)
            if isinstance(answered, WebhookResponse):
                return answered
            token = answered
        try:
            if routed.handler is not None:
                await _run_async(routed.handler, event)
        except Exception:
            await self._settle_async(event, token, False)
            return self._handler_failed(event)
        await self._settle_async(event, token, True)
        return _acknowledged(routed.kind, event.id)

    def _settle(self, event: WebhookEvent[Any], token: str | None, processed: bool) -> None:
        # A lease that cannot be settled means a later retry may run the
        # handler once more, never that this delivery is lost.
        if self._store is None or token is None:
            return
        try:
            _run(self._store.settle, event.id, token, processed)
        except Exception:
            self._logger.exception("webhook store could not settle delivery %s", event.id)

    async def _settle_async(
        self, event: WebhookEvent[Any], token: str | None, processed: bool
    ) -> None:
        if self._store is None or token is None:
            return
        try:
            await _run_async(self._store.settle, event.id, token, processed)
        except Exception:
            self._logger.exception("webhook store could not settle delivery %s", event.id)

    def _answer_claim(self, claim: Any, event: WebhookEvent[Any]) -> WebhookResponse | str | None:
        """Answer a repeat, or return the lease token to settle afterwards."""
        if not isinstance(claim, WebhookClaim):
            # A store that answers something else cannot be trusted either way.
            self._logger.error(
                "webhook store returned %s, not a WebhookClaim (delivery %s)",
                type(claim).__name__,
                event.id,
            )
            return WebhookResponse(status=503, body={"error": "store_unavailable", "id": event.id})
        state = claim.state
        if state is WebhookClaimState.PROCESSED:
            return _acknowledged("duplicate", event.id)
        if state is WebhookClaimState.IN_FLIGHT:
            # Another delivery of this id is being handled. The platform's
            # retry finds it processed once that one succeeds.
            return WebhookResponse(status=503, body={"error": "in_flight", "id": event.id})
        token = claim.token
        return token if state is WebhookClaimState.FRESH and isinstance(token, str) else None

    def _store_unavailable(self, event: WebhookEvent[Any]) -> WebhookResponse:
        # A store that cannot answer is not a duplicate signal: ask for a
        # redelivery instead of guessing either way.
        self._logger.exception("webhook store is unavailable (delivery %s)", event.id)
        return WebhookResponse(status=503, body={"error": "store_unavailable", "id": event.id})

    def _handler_failed(self, event: WebhookEvent[Any]) -> WebhookResponse:
        self._logger.exception("webhook handler for %s failed (delivery %s)", event.type, event.id)
        return WebhookResponse(status=500, body={"error": "handler_error", "id": event.id})

    def _prepare(
        self, method: str, headers: Mapping[str, str], body: bytes
    ) -> WebhookResponse | _Routed:
        if method.upper() != "POST":
            return WebhookResponse(
                status=405, body={"error": "method_not_allowed"}, headers={"Allow": "POST"}
            )
        if len(body) > MAX_BODY_BYTES:
            return _rejected(413, "payload_too_large")
        try:
            return self._verify_and_route(lower(headers), body)
        except FartherShoreError as error:
            payload: dict[str, Any] = {"error": error.code}
            if error.code is Code.WEBHOOK_SECRET_MISSING:
                payload["message"] = error.message
            return WebhookResponse(status=error.status, body=payload)
        except Exception:
            self._logger.exception("webhook signing secrets could not be loaded")
            return _rejected(503, "webhook_secrets_unavailable")

    def _verify_and_route(
        self, headers: Mapping[str, str], body: bytes
    ) -> WebhookResponse | _Routed:
        explicit = self._explicit is not None

        def verify(entries: list[_Secret]) -> tuple[str, int, list[_Secret]]:
            delivery_id, timestamp, matching = matching_secrets(
                body, headers, [entry.secret for entry in entries], self._now(), TOLERANCE_SECONDS
            )
            return delivery_id, timestamp, [e for e in entries if e.secret in matching]

        try:
            # A delivery that cannot be authentic never costs a platform call.
            signed_fields(headers, self._now(), TOLERANCE_SECONDS)
            secrets = self._explicit if self._explicit is not None else self._secrets(force=False)
            try:
                delivery_id, timestamp, matching = verify(secrets)
            except WebhookVerificationError as error:
                if explicit or error.reason != "no_matching_signature":
                    raise
                secrets = self._secrets(force=True)
                delivery_id, timestamp, matching = verify(secrets)
        except WebhookVerificationError as error:
            missing = error.reason is WebhookVerificationReason.MISSING_HEADERS
            return _rejected(400 if missing else 401, error.reason.value)

        try:
            envelope = _wire.loads_strict(body)
        except (ValueError, RecursionError):
            return _rejected(400, "invalid_json")

        if isinstance(envelope, dict):
            refusal = self._authorize(envelope, None if explicit else matching)
            # Reused secrets may predate a new environment the endpoint now
            # covers: read them once more before refusing.
            if refusal is not None and refusal.status == 401 and not explicit:
                try:
                    _, _, matching = verify(self._secrets(force=True))
                except WebhookVerificationError:
                    matching = []
                refusal = self._authorize(envelope, matching)
            if refusal is not None:
                return refusal

        if (
            not isinstance(envelope, dict)
            or not isinstance(envelope.get("id"), str)
            or not isinstance(envelope.get("type"), str)
        ):
            return _rejected(400, "invalid_envelope")
        # A body whose id differs from the signed webhook-id was re-wrapped.
        if envelope["id"] != delivery_id:
            return _rejected(400, "invalid_envelope")
        event_type: str = envelope["type"]
        known = event_type in DATA_FIELDS or event_type == TEST_EVENT
        if known and not envelope_valid(envelope):
            return _rejected(400, "invalid_envelope")

        label = parse_label(envelope.get("environment"))
        data = envelope.get("data")
        event = WebhookEvent(
            id=delivery_id,
            type=event_type,
            created_at=str(envelope.get("createdAt") or ""),
            business_id=str(envelope.get("businessId") or ""),
            environment=label
            or Environment(id=None, slug="", name="", kind=EnvironmentKind.PRODUCTION),
            data=data if isinstance(data, dict) else {},
            signed_at=datetime.fromtimestamp(timestamp, tz=timezone.utc),
        )

        if not known:
            # An event type newer than this SDK is always acknowledged, so a
            # platform release never causes a retry storm.
            observer = _swallow(self.on_unknown) if self.on_unknown is not None else None
            return _Routed(event, observer, "unknown_type")
        handler = self.handlers.get(event_type)
        return _Routed(event, handler, "handled" if handler is not None else "ignored")

    def _authorize(
        self, envelope: dict[str, Any], matching: list[_Secret] | None
    ) -> WebhookResponse | None:
        """Refuse an event for an environment or business this key does not serve."""
        environment_id = envelope.get("environmentId", "")
        if not (environment_id is None or isinstance(environment_id, str)) or (
            "environmentId" not in envelope
        ):
            return _rejected(400, "invalid_envelope")
        label = parse_label(envelope.get("environment"))
        if label is None or label.id != environment_id:
            return _rejected(400, "invalid_envelope")
        authorization = self._authorization(environment_id)
        listed = next((e for e in authorization.environments if e.id == label.id), None)
        # A live id is the environment's identity; its slug, name and branch
        # may have been renamed since the event was signed. Refuse only a
        # label that changes kind or claims another live environment's slug,
        # name or branch.
        if listed is not None:
            mismatch = listed.kind != label.kind or any(
                getattr(listed, name) != getattr(label, name)
                and any(
                    other is not listed and getattr(other, name) == getattr(label, name)
                    for other in authorization.environments
                )
                for name in ("slug", "name", "branch")
            )
        else:
            mismatch = label.kind == "production" or any(
                other.slug == label.slug or other.branch == label.branch
                for other in authorization.environments
            )
        if mismatch:
            return _rejected(401, "environment_mismatch")
        historical = environment_id is not None and listed is None

        def covers_kind(scope: str) -> bool:
            return (
                scope == "all"
                or scope == f"kind:{label.kind}"
                or (scope == "non-production" and label.kind != "production")
            )

        # Only a broad scope may authorize an environment that no longer
        # exists; a scope naming environments keeps exact-id custody.
        if matching is not None and not any(
            environment_id in entry.environment_ids or (historical and covers_kind(entry.scope))
            for entry in matching
        ):
            return _rejected(401, "environment_mismatch")
        if not (historical and covers_kind(authorization.scope)) and not (
            authorization.accepts.allows(environment_id)
        ):
            return _rejected(401, "environment_mismatch")
        if not authorization.serves(listed or label):
            return _rejected(401, "environment_mismatch")
        if envelope.get("businessId") != authorization.business_id:
            return _rejected(401, "business_mismatch")
        return None

    def _secrets(self, *, force: bool) -> list[_Secret]:
        now = self._now()
        with self._lock:
            cached = self._cached
            fresh = cached is not None and now < cached[1]
            forced_recently = now - self._last_forced < _SECRETS_FORCED_REFRESH
            if cached is not None and (forced_recently if force else fresh):
                return self._flatten(cached[0], now)
            if self._failed is not None and now < self._failed[1]:
                raise self._failed[0]
        try:
            body = self._flight.do(self._fetch)
        except Exception as error:
            # Unsigned traffic must not turn into a call per request.
            with self._lock:
                self._failed = (error, self._now() + _SECRETS_FAILURE_BACKOFF)
            raise
        fetched_at = self._now()
        refresh_after = body.get("refreshAfterSeconds")
        lifetime = float(refresh_after) if isinstance(refresh_after, (int, float)) else 0.0
        with self._lock:
            self._failed = None
            if force:
                # Stamped once the read succeeds, so deliveries that arrive
                # during it wait for it instead of using the old secrets.
                self._last_forced = fetched_at
            self._cached = (body, fetched_at + min(max(0.0, lifetime), _SECRETS_MAX_CACHE))
        return self._flatten(body, fetched_at)

    def _fetch(self) -> dict[str, Any]:
        response = self._transport(
            HTTPRequest(
                method="GET",
                url=self._api_url + _SECRETS_PATH,
                headers={
                    "Authorization": f"Bearer {self._secret_key}",
                    "Accept": "application/json",
                },
                timeout=_SECRETS_TIMEOUT,
            )
        )
        if not 200 <= response.status <= 299:
            raise FartherShoreError(
                Code.WEBHOOK_SECRETS_UNAVAILABLE,
                f"webhook signing secrets could not be read (HTTP {response.status}); check "
                "the secret key's webhook_secrets permission",
                status=503,
            )
        body = _wire.loads_strict(response.body)
        if not isinstance(body, dict) or not isinstance(body.get("secrets"), list):
            raise ValueError("malformed webhook secrets response")
        return body

    @staticmethod
    def _flatten(body: dict[str, Any], now: float) -> list[_Secret]:
        secrets: list[_Secret] = []
        for entry in body["secrets"]:
            scope = entry.get("scope") if isinstance(entry, dict) else None
            ids = entry.get("environmentIds") if isinstance(entry, dict) else None
            # An unknown scope or unresolved ids cannot authorize any event.
            if (
                not isinstance(scope, str)
                or not _SCOPE.fullmatch(scope)
                or not isinstance(ids, list)
                or not all(item is None or (isinstance(item, str) and item) for item in ids)
                or not isinstance(entry.get("secret"), str)
            ):
                raise FartherShoreError(
                    Code.WEBHOOK_SECRETS_UNAVAILABLE,
                    "webhook signing secret authorization is missing or invalid",
                    status=503,
                )
            secrets.append(_Secret(entry["secret"], scope, tuple(ids)))
            previous, expires = entry.get("previousSecret"), entry.get("previousSecretExpiresAt")
            if isinstance(previous, str) and previous and isinstance(expires, str):
                try:
                    expires_at = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at.timestamp() > now:
                    secrets.append(_Secret(previous, scope, tuple(ids)))
        if not secrets:
            raise FartherShoreError(
                Code.WEBHOOK_SECRET_MISSING,
                "no webhook signing secret is available for this key; bind a backend URL or "
                "create a webhook endpoint within the key's scope",
                status=503,
            )
        return secrets


def _acknowledged(kind: str, delivery_id: str) -> WebhookResponse:
    return WebhookResponse(status=200, body={"ok": True, "kind": kind, "id": delivery_id})


async def _await(awaitable: Awaitable[Any]) -> Any:
    return await awaitable


def _run(function: Callable[..., Any], *args: Any) -> Any:
    """Call a function that may be a coroutine function, from blocking code."""
    result = function(*args)
    if not inspect.isawaitable(result):
        return result
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_await(result))
    # Called from inside a running event loop: the coroutine gets its own.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _await(result)).result()


async def _run_async(function: Callable[..., Any], *args: Any) -> Any:
    """Call a function that may block, without blocking the event loop."""
    if inspect.iscoroutinefunction(function):
        return await function(*args)
    result = await asyncio.to_thread(function, *args)
    return await result if inspect.isawaitable(result) else result


def _swallow(handler: WebhookHandler) -> WebhookHandler:
    """Wrap an observer so its failure never changes the acknowledgement."""
    logger = logging.getLogger("farthershore_backend")

    async def quiet_async(pending: Awaitable[None]) -> None:
        try:
            await pending
        except Exception:
            logger.exception("on_unknown handler failed")

    def quiet(event: WebhookEvent[Any]) -> Awaitable[None] | None:
        try:
            result = handler(event)
        except Exception:
            logger.exception("on_unknown handler failed")
            return None
        return quiet_async(result) if inspect.isawaitable(result) else None

    return quiet
