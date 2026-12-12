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
from typing import Any, Union

from . import _names, _wire
from ._errors import ConfigurationError, FartherShoreError, WebhookVerificationError
from ._http import HTTPClient, HTTPRequest
from ._platform import Accepts, Config, Environment, Flight
from ._vocabulary import (
    EnvironmentKind,
    ErrorCode,
    WebhookClaimState,
    WebhookEventType,
    WebhookOutcome,
    WebhookVerificationReason,
    status_for_code,
)
from ._warnings import _safe_warn
from ._webhook_events import (
    DATA_FIELDS,
    TEST_EVENT,
    WebhookEvent,
    envelope_valid,
    parse_label,
)
from ._webhook_signing import (
    TOLERANCE_SECONDS,
    lower,
    matching_secrets,
    secret_key_bytes,
    signed_fields,
)
from ._webhook_store import WebhookClaim, WebhookResponse, WebhookStore

MAX_BODY_BYTES = 1024 * 1024

_SECRETS_PATH = "/v1/runtime/webhook-secrets"
_SECRETS_TIMEOUT = 5.0
_SECRETS_MAX_CACHE = 300.0
_SECRETS_FORCED_REFRESH = 10.0
_SECRETS_FAILURE_BACKOFF = 5.0
_SCOPE = re.compile(r"(all|production|non-production|kind:[^:]+|env:.+)", re.DOTALL)
# Secret scopes that cover a whole kind of environment.
_SCOPE_ALL = "all"
_SCOPE_NON_PRODUCTION = "non-production"
_SCOPE_KIND = "kind:"
# How a delivery that failed its signature check is answered.
_VERIFICATION_STATUS = {
    WebhookVerificationReason.MISSING_HEADERS: 400,
    WebhookVerificationReason.INVALID_TIMESTAMP: 401,
    WebhookVerificationReason.TIMESTAMP_OUT_OF_TOLERANCE: 401,
    WebhookVerificationReason.NO_MATCHING_SIGNATURE: 401,
}


WebhookHandler = Callable[[WebhookEvent[Any]], Union[Awaitable[None], None]]


@dataclass(frozen=True)
class _Routed:
    event: WebhookEvent[Any]
    handler: WebhookHandler | None
    outcome: WebhookOutcome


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


def _rejected(code: ErrorCode, delivery_id: str | None = None) -> WebhookResponse:
    status = status_for_code(code)
    assert status is not None
    body: dict[str, Any] = {_names.FIELD_ERROR: code.value}
    if delivery_id is not None:
        body[_names.FIELD_ID] = delivery_id
    return WebhookResponse(status=status, body=body)


def _unverified(reason: WebhookVerificationReason) -> WebhookResponse:
    return WebhookResponse(
        status=_VERIFICATION_STATUS[reason], body={_names.FIELD_ERROR: reason.value}
    )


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
        transport: HTTPClient,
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
            if isinstance(explicit_secrets, str) or not explicit_secrets:
                raise ConfigurationError("webhook_secrets must list at least one signing secret")
            for secret in explicit_secrets:
                try:
                    secret_key_bytes(secret)
                except (ValueError, AttributeError):
                    raise ConfigurationError(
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
        return _acknowledged(routed.outcome, event.id)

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
        return _acknowledged(routed.outcome, event.id)

    def _settle(self, event: WebhookEvent[Any], token: str | None, processed: bool) -> None:
        # A lease that cannot be settled means a later retry may run the
        # handler once more, never that this delivery is lost.
        if self._store is None or token is None:
            return
        try:
            _run(self._store.settle, event.id, token, processed)
        except Exception:
            _safe_warn(
                self._logger.exception, "webhook store could not settle delivery %s", event.id
            )

    async def _settle_async(
        self, event: WebhookEvent[Any], token: str | None, processed: bool
    ) -> None:
        if self._store is None or token is None:
            return
        try:
            await _run_async(self._store.settle, event.id, token, processed)
        except Exception:
            _safe_warn(
                self._logger.exception, "webhook store could not settle delivery %s", event.id
            )

    def _answer_claim(self, claim: Any, event: WebhookEvent[Any]) -> WebhookResponse | str | None:
        """Answer a repeat, or return the lease token to settle afterwards."""
        if not isinstance(claim, WebhookClaim):
            # A store that answers something else cannot be trusted either way.
            _safe_warn(
                self._logger.error,
                "webhook store returned %s, not a WebhookClaim (delivery %s)",
                type(claim).__name__,
                event.id,
            )
            return _rejected(ErrorCode.STORE_UNAVAILABLE, event.id)
        state = claim.state
        if state is WebhookClaimState.PROCESSED:
            return _acknowledged(WebhookOutcome.DUPLICATE, event.id)
        if state is WebhookClaimState.IN_FLIGHT:
            # Another delivery of this id is being handled. The platform's
            # retry finds it processed once that one succeeds.
            return _rejected(ErrorCode.IN_FLIGHT, event.id)
        token = claim.token
        if state is WebhookClaimState.FRESH and isinstance(token, str):
            return token
        return None

    def _store_unavailable(self, event: WebhookEvent[Any]) -> WebhookResponse:
        # A store that cannot answer is not a duplicate signal: ask for a
        # redelivery instead of guessing either way.
        _safe_warn(self._logger.exception, "webhook store is unavailable (delivery %s)", event.id)
        return _rejected(ErrorCode.STORE_UNAVAILABLE, event.id)

    def _handler_failed(self, event: WebhookEvent[Any]) -> WebhookResponse:
        _safe_warn(
            self._logger.exception,
            "webhook handler for %s failed (delivery %s)",
            event.type,
            event.id,
        )
        return _rejected(ErrorCode.HANDLER_ERROR, event.id)

    def _prepare(
        self, method: str, headers: Mapping[str, str], body: bytes
    ) -> WebhookResponse | _Routed:
        if method.upper() != _names.METHOD_POST:
            refused = _rejected(ErrorCode.METHOD_NOT_ALLOWED)
            return WebhookResponse(
                status=refused.status,
                body=refused.body,
                headers={_names.HEADER_ALLOW: _names.METHOD_POST},
            )
        if len(body) > MAX_BODY_BYTES:
            return _rejected(ErrorCode.PAYLOAD_TOO_LARGE)
        try:
            return self._verify_and_route(lower(headers), body)
        except FartherShoreError as error:
            if error.code is None or error.status is None:
                raise
            payload: dict[str, Any] = {_names.FIELD_ERROR: error.code.value}
            if error.code is ErrorCode.WEBHOOK_SECRET_MISSING:
                payload[_names.FIELD_MESSAGE] = error.message
            return WebhookResponse(status=error.status, body=payload)
        except Exception:
            _safe_warn(self._logger.exception, "webhook signing secrets could not be loaded")
            return _rejected(ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE)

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
            if self._explicit is not None:
                secrets = self._explicit
            else:
                secrets = self._secrets(force=False)
            try:
                delivery_id, timestamp, matching = verify(secrets)
            except WebhookVerificationError as error:
                if explicit or error.reason is not WebhookVerificationReason.NO_MATCHING_SIGNATURE:
                    raise
                secrets = self._secrets(force=True)
                delivery_id, timestamp, matching = verify(secrets)
        except WebhookVerificationError as error:
            return _unverified(error.reason)

        try:
            envelope = _wire.loads_strict(body)
        except (ValueError, RecursionError):
            return _rejected(ErrorCode.INVALID_JSON)

        if isinstance(envelope, dict):
            scoped: list[_Secret] | None = matching
            if explicit:
                scoped = None
            refusal = self._authorize(envelope, scoped)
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
            # A body whose id differs from the signed webhook-id was re-wrapped.
            or envelope["id"] != delivery_id
        ):
            return _rejected(ErrorCode.INVALID_ENVELOPE)
        return self._route(envelope, delivery_id, timestamp)

    def _route(
        self, envelope: dict[str, Any], delivery_id: str, timestamp: int
    ) -> WebhookResponse | _Routed:
        """Build the event a verified, authorized envelope carries, and find its handler."""
        raw_type: str = envelope["type"]
        known = raw_type in DATA_FIELDS or raw_type == TEST_EVENT
        if known and not envelope_valid(envelope):
            return _rejected(ErrorCode.INVALID_ENVELOPE)

        event_type: WebhookEventType | str = raw_type
        if known:
            event_type = WebhookEventType(raw_type)
        label = parse_label(envelope.get("environment"))
        if label is None:
            label = Environment(id=None, slug="", name="", kind=EnvironmentKind.PRODUCTION)
        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {}
        event = WebhookEvent(
            id=delivery_id,
            type=event_type,
            created_at=str(envelope.get("createdAt") or ""),
            business_id=str(envelope.get("businessId") or ""),
            environment=label,
            data=data,
            signed_at=datetime.fromtimestamp(timestamp, tz=timezone.utc),
        )

        if not known:
            # An event type newer than this SDK is always acknowledged, so a
            # platform release never causes a retry storm.
            observer = None
            if self.on_unknown is not None:
                observer = _swallow(self.on_unknown, self._logger)
            return _Routed(event, observer, WebhookOutcome.UNKNOWN_TYPE)
        handler = self.handlers.get(event_type)
        if handler is None:
            return _Routed(event, None, WebhookOutcome.IGNORED)
        return _Routed(event, handler, WebhookOutcome.HANDLED)

    def _authorize(
        self, envelope: dict[str, Any], matching: list[_Secret] | None
    ) -> WebhookResponse | None:
        """Refuse an event for an environment or business this key does not serve."""
        environment_id = envelope.get("environmentId", "")
        if not (environment_id is None or isinstance(environment_id, str)) or (
            "environmentId" not in envelope
        ):
            return _rejected(ErrorCode.INVALID_ENVELOPE)
        label = parse_label(envelope.get("environment"))
        if label is None or label.id != environment_id:
            return _rejected(ErrorCode.INVALID_ENVELOPE)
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
            mismatch = label.kind is EnvironmentKind.PRODUCTION or any(
                other.slug == label.slug or other.branch == label.branch
                for other in authorization.environments
            )
        if mismatch:
            return _rejected(ErrorCode.ENVIRONMENT_MISMATCH)
        historical = environment_id is not None and listed is None

        def covers_kind(scope: str) -> bool:
            return (
                scope == _SCOPE_ALL
                or scope == _SCOPE_KIND + label.kind.value
                or (scope == _SCOPE_NON_PRODUCTION and label.kind is not EnvironmentKind.PRODUCTION)
            )

        # Only a broad scope may authorize an environment that no longer
        # exists; a scope naming environments keeps exact-id custody.
        if matching is not None and not any(
            environment_id in entry.environment_ids or (historical and covers_kind(entry.scope))
            for entry in matching
        ):
            return _rejected(ErrorCode.ENVIRONMENT_MISMATCH)
        if not (historical and covers_kind(authorization.scope)) and not (
            authorization.accepts.allows(environment_id)
        ):
            return _rejected(ErrorCode.ENVIRONMENT_MISMATCH)
        if not authorization.serves(listed or label):
            return _rejected(ErrorCode.ENVIRONMENT_MISMATCH)
        if envelope.get("businessId") != authorization.business_id:
            return _rejected(ErrorCode.BUSINESS_MISMATCH)
        return None

    def _secrets(self, *, force: bool) -> list[_Secret]:
        now = self._now()
        with self._lock:
            cached = self._cached
            fresh = cached is not None and now < cached[1]
            forced_recently = now - self._last_forced < _SECRETS_FORCED_REFRESH
            usable = fresh
            if force:
                usable = forced_recently
            if cached is not None and usable:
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
        lifetime = 0.0
        if isinstance(refresh_after, (int, float)):
            lifetime = float(refresh_after)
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
                method=_names.METHOD_GET,
                url=self._api_url + _SECRETS_PATH,
                headers={
                    _names.HEADER_AUTHORIZATION: _names.BEARER + self._secret_key,
                    _names.HEADER_ACCEPT: _names.JSON,
                },
                timeout=_SECRETS_TIMEOUT,
            )
        )
        if not 200 <= response.status <= 299:
            raise FartherShoreError(
                ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE,
                f"webhook signing secrets could not be read (HTTP {response.status}); check "
                "the secret key's webhook_secrets permission",
            )
        body = _wire.loads_strict(response.body)
        if not isinstance(body, dict) or not isinstance(body.get("secrets"), list):
            raise ValueError("malformed webhook secrets response")
        return body

    @staticmethod
    def _flatten(body: dict[str, Any], now: float) -> list[_Secret]:
        secrets: list[_Secret] = []
        for entry in body["secrets"]:
            scope, ids = None, None
            if isinstance(entry, dict):
                scope, ids = entry.get("scope"), entry.get("environmentIds")
            # An unknown scope or unresolved ids cannot authorize any event.
            if (
                not isinstance(scope, str)
                or not _SCOPE.fullmatch(scope)
                or not isinstance(ids, list)
                or not all(item is None or (isinstance(item, str) and item) for item in ids)
                or not isinstance(entry.get("secret"), str)
            ):
                raise FartherShoreError(
                    ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE,
                    "webhook signing secret authorization is missing or invalid",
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
                ErrorCode.WEBHOOK_SECRET_MISSING,
                "no webhook signing secret is available for this key; bind a backend URL or "
                "create a webhook endpoint within the key's scope",
            )
        return secrets


def _acknowledged(outcome: WebhookOutcome, delivery_id: str) -> WebhookResponse:
    return WebhookResponse(
        status=200,
        body={
            _names.FIELD_OK: True,
            _names.FIELD_KIND: outcome.value,
            _names.FIELD_ID: delivery_id,
        },
    )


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
    if inspect.isawaitable(result):
        return await result
    return result


def _swallow(handler: WebhookHandler, logger: logging.Logger) -> WebhookHandler:
    """Wrap an observer so its failure never changes the acknowledgement."""

    async def quiet_async(pending: Awaitable[None]) -> None:
        try:
            await pending
        except Exception:
            _safe_warn(logger.exception, "on_unknown handler failed")

    def quiet(event: WebhookEvent[Any]) -> Awaitable[None] | None:
        try:
            result = handler(event)
        except Exception:
            _safe_warn(logger.exception, "on_unknown handler failed")
            return None
        if inspect.isawaitable(result):
            return quiet_async(result)
        return None

    return quiet
