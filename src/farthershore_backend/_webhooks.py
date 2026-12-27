"""The receiver that answers platform webhooks for one client."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Union

from . import _names, _signing
from ._errors import FartherShoreError, WebhookVerificationError
from ._platform import Accepts, Config, Environment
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
from ._webhook_signing import WebhookDelivery, check_delivery, lower
from ._webhook_store import WebhookClaim, WebhookRejection, WebhookResponse, WebhookStore

MAX_BODY_BYTES = 1024 * 1024

# Key scopes that cover a whole kind of environment.
_SCOPE_ALL = "all"
_SCOPE_NON_PRODUCTION = "non-production"
_SCOPE_KIND = "kind:"
# The observers, as a failure of one is logged.
_ON_UNKNOWN = "on_unknown"
_ON_REJECTED = "on_rejected"
_ON_DUPLICATE = "on_duplicate"
# How a delivery that failed its signature check is answered.
_VERIFICATION_STATUS = {
    WebhookVerificationReason.MISSING_HEADERS: 400,
    WebhookVerificationReason.INVALID_TIMESTAMP: 401,
    WebhookVerificationReason.TIMESTAMP_OUT_OF_TOLERANCE: 401,
    WebhookVerificationReason.NO_MATCHING_SIGNATURE: 401,
}


WebhookHandler = Callable[[WebhookEvent[Any]], Union[Awaitable[None], None]]
RejectionObserver = Callable[[WebhookRejection], Union[Awaitable[None], None]]
_Refusal = Union[ErrorCode, WebhookVerificationReason]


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
            business_id=config.identity.business_id,
            scope=config.scope,
            environments=config.environments,
            accepts=config.accepts,
            serves=config.serves,
        )


class _Rejected(Exception):
    """A delivery to refuse before any handler runs."""

    def __init__(self, reason: _Refusal, detail: str | None = None) -> None:
        super().__init__(reason.value)
        self.rejection = WebhookRejection(reason, detail)


def _refused(code: ErrorCode, delivery_id: str) -> WebhookResponse:
    """Ask for a redelivery of an event that was accepted but not handled."""
    status = status_for_code(code)
    assert status is not None
    return WebhookResponse(
        status=status, body={_names.FIELD_ERROR: code.value, _names.FIELD_ID: delivery_id}
    )


def _rejection_status(reason: _Refusal) -> int:
    if isinstance(reason, WebhookVerificationReason):
        return _VERIFICATION_STATUS[reason]
    status = status_for_code(reason)
    assert status is not None
    return status


class Receiver:
    """Answers the webhook path for one client.

    A delivery verifies against the trusted platform roots and must name this
    client's secret key, so nothing is fetched to verify it. Nothing is
    remembered between deliveries.
    """

    def __init__(
        self,
        *,
        key_id: str,
        roots: Sequence[_signing.PlatformRoot],
        authorization: Callable[[str | None], Authorization],
        store: WebhookStore | None,
        now: Callable[[], float],
        logger: logging.Logger,
    ) -> None:
        self._key_id = key_id
        self._roots = roots
        self._authorization = authorization
        self._now = now
        self._logger = logger
        self._store = store
        self.handlers: dict[str, WebhookHandler] = {}
        self.on_unknown: WebhookHandler | None = None
        self.on_rejected: RejectionObserver | None = None
        self.on_duplicate: WebhookHandler | None = None

    def handle(
        self, method: str, headers: Mapping[str, str], body: bytes | None
    ) -> WebhookResponse:
        routed = self._prepare(method, headers, body)
        if isinstance(routed, _Rejected):
            return self._reject(routed.rejection)
        if isinstance(routed, WebhookResponse):
            return routed
        event, store, token = routed.event, self._store, None
        if store is not None:
            try:
                claim = _run(store.claim, event.id)
            except Exception:
                return self._store_unavailable(event)
            if _is_repeat(claim):
                self._observe(_ON_DUPLICATE, self.on_duplicate, event)
                return _acknowledged(WebhookOutcome.DUPLICATE, event.id)
            answered = self._answer_claim(claim, event)
            if isinstance(answered, WebhookResponse):
                return answered
            token = answered
        try:
            if routed.outcome is WebhookOutcome.UNKNOWN_TYPE:
                self._observe(_ON_UNKNOWN, self.on_unknown, event)
            elif routed.handler is not None:
                _run(routed.handler, event)
        except Exception:
            self._settle(event, token, False)
            return self._handler_failed(event)
        self._settle(event, token, True)
        return _acknowledged(routed.outcome, event.id)

    async def handle_async(
        self, method: str, headers: Mapping[str, str], body: bytes | None
    ) -> WebhookResponse:
        routed = await asyncio.to_thread(self._prepare, method, headers, body)
        if isinstance(routed, _Rejected):
            return await self._reject_async(routed.rejection)
        if isinstance(routed, WebhookResponse):
            return routed
        event, store, token = routed.event, self._store, None
        if store is not None:
            try:
                claim = await _run_async(store.claim, event.id)
            except Exception:
                return self._store_unavailable(event)
            if _is_repeat(claim):
                await self._observe_async(_ON_DUPLICATE, self.on_duplicate, event)
                return _acknowledged(WebhookOutcome.DUPLICATE, event.id)
            answered = self._answer_claim(claim, event)
            if isinstance(answered, WebhookResponse):
                return answered
            token = answered
        try:
            if routed.outcome is WebhookOutcome.UNKNOWN_TYPE:
                await self._observe_async(_ON_UNKNOWN, self.on_unknown, event)
            elif routed.handler is not None:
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
            self._settle_failed(event)

    async def _settle_async(
        self, event: WebhookEvent[Any], token: str | None, processed: bool
    ) -> None:
        if self._store is None or token is None:
            return
        try:
            await _run_async(self._store.settle, event.id, token, processed)
        except Exception:
            self._settle_failed(event)

    def _settle_failed(self, event: WebhookEvent[Any]) -> None:
        _safe_warn(
            self._logger.exception,
            "webhook store could not settle %s (delivery %s)",
            event.type,
            event.id,
        )

    def _answer_claim(self, claim: Any, event: WebhookEvent[Any]) -> WebhookResponse | str | None:
        """Refuse a delivery that is in flight, or return the lease token to settle afterwards."""
        if not isinstance(claim, WebhookClaim):
            # A store that answers something else cannot be trusted either way.
            _safe_warn(
                self._logger.error,
                "webhook store returned %s, not a WebhookClaim, for %s (delivery %s)",
                type(claim).__name__,
                event.type,
                event.id,
            )
            return _refused(ErrorCode.STORE_UNAVAILABLE, event.id)
        state = claim.state
        if state is WebhookClaimState.IN_FLIGHT:
            # Another delivery of this id is being handled. The platform's
            # retry finds it processed once that one succeeds.
            return _refused(ErrorCode.IN_FLIGHT, event.id)
        token = claim.token
        if state is WebhookClaimState.FRESH and isinstance(token, str):
            return token
        return None

    def _store_unavailable(self, event: WebhookEvent[Any]) -> WebhookResponse:
        # A store that cannot answer is not a duplicate signal: ask for a
        # redelivery instead of guessing either way.
        _safe_warn(
            self._logger.exception,
            "webhook store is unavailable for %s (delivery %s)",
            event.type,
            event.id,
        )
        return _refused(ErrorCode.STORE_UNAVAILABLE, event.id)

    def _handler_failed(self, event: WebhookEvent[Any]) -> WebhookResponse:
        _safe_warn(
            self._logger.exception,
            "webhook handler for %s failed (delivery %s)",
            event.type,
            event.id,
        )
        return _refused(ErrorCode.HANDLER_ERROR, event.id)

    def _reject(self, rejection: WebhookRejection) -> WebhookResponse:
        """Answer a delivery that is refused, and tell the observer."""
        self._observe(_ON_REJECTED, self.on_rejected, rejection)
        return _rejection_answer(rejection)

    async def _reject_async(self, rejection: WebhookRejection) -> WebhookResponse:
        await self._observe_async(_ON_REJECTED, self.on_rejected, rejection)
        return _rejection_answer(rejection)

    def _observer_failed(self, name: str, seen: WebhookEvent[Any] | WebhookRejection) -> None:
        if isinstance(seen, WebhookRejection):
            # The delivery id was not verified, so it is not repeated.
            _safe_warn(
                self._logger.exception, "%s handler failed (refused: %s)", name, seen.reason.value
            )
            return
        _safe_warn(
            self._logger.exception,
            "%s handler failed for %s (delivery %s)",
            name,
            seen.type,
            seen.id,
        )

    def _observe(
        self,
        name: str,
        observer: Callable[[Any], Any] | None,
        seen: WebhookEvent[Any] | WebhookRejection,
    ) -> None:
        """Call an observer. Its failure never changes the answer."""
        if observer is None:
            return
        try:
            _run(observer, seen)
        except Exception:
            self._observer_failed(name, seen)

    async def _observe_async(
        self,
        name: str,
        observer: Callable[[Any], Any] | None,
        seen: WebhookEvent[Any] | WebhookRejection,
    ) -> None:
        if observer is None:
            return
        try:
            await _run_async(observer, seen)
        except Exception:
            self._observer_failed(name, seen)

    def _prepare(
        self, method: str, headers: Mapping[str, str], body: bytes | None
    ) -> WebhookResponse | _Rejected | _Routed:
        if method.upper() != _names.METHOD_POST:
            return WebhookResponse(
                status=_rejection_status(ErrorCode.METHOD_NOT_ALLOWED),
                body={_names.FIELD_ERROR: ErrorCode.METHOD_NOT_ALLOWED.value},
                headers={_names.HEADER_ALLOW: _names.METHOD_POST},
            )
        if body is None or len(body) > MAX_BODY_BYTES:
            return _Rejected(
                ErrorCode.PAYLOAD_TOO_LARGE, f"the body exceeds the {MAX_BODY_BYTES}-byte limit"
            )
        try:
            return self._verify_and_route(lower(headers), body)
        except _Rejected as rejected:
            return rejected
        except WebhookVerificationError as error:
            return _Rejected(error.reason, error.detail)
        except FartherShoreError as error:
            if not isinstance(error.code, ErrorCode) or error.status is None:
                raise
            # What this key may receive could not be read.
            return _Rejected(error.code, error.message)
        except Exception:
            _safe_warn(self._logger.exception, "a webhook delivery could not be checked")
            return WebhookResponse(
                status=_rejection_status(ErrorCode.INTERNAL_ERROR),
                body={_names.FIELD_ERROR: ErrorCode.INTERNAL_ERROR.value},
            )

    def _verify_and_route(self, headers: Mapping[str, str], body: bytes) -> _Routed:
        delivery, envelope = check_delivery(
            body, headers, key_id=self._key_id, roots=self._roots, now=self._now()
        )
        self._authorize(envelope)
        # A body whose id differs from the signed delivery id was re-wrapped.
        if envelope.get("id") != delivery.id:
            raise _Rejected(ErrorCode.INVALID_ENVELOPE, "the body names another delivery id")
        return self._route(envelope, delivery)

    def _route(self, envelope: dict[str, Any], delivery: WebhookDelivery) -> _Routed:
        """Build the event a verified, authorized envelope carries, and find its handler."""
        raw_type = delivery.type
        known = raw_type in DATA_FIELDS or raw_type == TEST_EVENT
        if known and not envelope_valid(envelope):
            raise _Rejected(ErrorCode.INVALID_ENVELOPE, "the event does not have its type's shape")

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
            id=delivery.id,
            type=event_type,
            created_at=str(envelope.get("createdAt") or ""),
            business_id=delivery.business_id,
            environment=label,
            data=data,
            signed_at=delivery.signed_at,
        )

        if not known:
            # An event type newer than this SDK is always acknowledged, so a
            # platform release never causes a retry storm.
            return _Routed(event, None, WebhookOutcome.UNKNOWN_TYPE)
        handler = self.handlers.get(event_type)
        if handler is None:
            return _Routed(event, None, WebhookOutcome.IGNORED)
        return _Routed(event, handler, WebhookOutcome.HANDLED)

    def _authorize(self, envelope: dict[str, Any]) -> None:
        """Refuse an event for an environment or business this key does not serve."""
        label = parse_label(envelope.get("environment"))
        # The signature check read the id leniently: absent means production.
        if (
            "environmentId" not in envelope
            or label is None
            or label.id != envelope["environmentId"]
        ):
            raise _Rejected(ErrorCode.INVALID_ENVELOPE, "the event's environment is malformed")
        environment_id = label.id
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
            raise _Rejected(
                ErrorCode.ENVIRONMENT_MISMATCH,
                "the event's environment label contradicts the business's environments",
            )
        historical = environment_id is not None and listed is None

        def covers_kind(scope: str) -> bool:
            return (
                scope == _SCOPE_ALL
                or scope == _SCOPE_KIND + label.kind.value
                or (scope == _SCOPE_NON_PRODUCTION and label.kind is not EnvironmentKind.PRODUCTION)
            )

        # The signature already names this key as one that may receive the
        # event. Only a broad scope admits an environment that is gone.
        if not (historical and covers_kind(authorization.scope)) and not (
            authorization.accepts.allows(environment_id)
        ):
            raise _Rejected(
                ErrorCode.ENVIRONMENT_MISMATCH, "this secret key does not serve the environment"
            )
        if not authorization.serves(listed or label):
            raise _Rejected(
                ErrorCode.ENVIRONMENT_MISMATCH,
                "this client is for another environment, or the preview name it was given "
                "fits more than one",
            )
        if envelope["businessId"] != authorization.business_id:
            raise _Rejected(ErrorCode.BUSINESS_MISMATCH)


def _is_repeat(claim: object) -> bool:
    return isinstance(claim, WebhookClaim) and claim.state is WebhookClaimState.PROCESSED


def _rejection_answer(rejection: WebhookRejection) -> WebhookResponse:
    return WebhookResponse(
        status=_rejection_status(rejection.reason),
        body={_names.FIELD_ERROR: rejection.reason.value},
    )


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
