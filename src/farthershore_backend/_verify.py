from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import _wire
from ._claims import SignedContext, decode_context
from ._errors import Code, FartherShoreError
from ._nonce import RefreshLimiter
from ._platform import Config, Environment, WouldBlock
from ._usage import ResponseHeaders

_INTEGER = re.compile(r"[+-]?[0-9]{1,19}")
_INT64_MAX = 2**63 - 1


@dataclass(frozen=True)
class Request:
    """One inbound HTTP request to verify.

    The middleware fills it in. Build one yourself only when integrating a
    framework that has no adapter.

    Attributes:
        method: The HTTP method.
        path: The request path exactly as it was sent: no host, no query, and
            not percent-decoded.
        raw_query: The query exactly as it was sent, without the leading
            ``?``.
        headers: The request headers, with lower-case names. When a header
            was sent more than once, use its first value.
        body: The raw request body. Leave it ``None`` when ``body_exempt`` is
            true.
        body_exempt: The body was not read because its content type is exempt
            from hashing. See :func:`body_hash_exempt`.
        response: Lets usage reported before the response starts ride the
            response headers. Without it, usage is delivered with a separate
            call.
    """

    method: str
    path: str
    raw_query: str = ""
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes | None = field(default=None, repr=False)
    body_exempt: bool = False
    response: ResponseHeaders | None = None


@dataclass(frozen=True)
class Checked:
    """A request whose signature and claims hold, before its id is consumed."""

    request_id: str
    business_id: str
    backend_id: str
    route_id: str
    policy_version: str
    timestamp: int
    body_hash: str
    environment: Environment
    signed: SignedContext | None


def _refuse(code: Code, message: str) -> FartherShoreError:
    return FartherShoreError(code, message)


def _check_timestamp(timestamp: int, now: float, config: Config) -> None:
    delta = abs(int(now) - timestamp)
    if delta <= config.replay_window_seconds:
        return
    if delta <= config.replay_window_seconds + config.clock_skew_seconds:
        raise _refuse(
            Code.CLOCK_SKEW,
            "x-fs-timestamp is outside the replay window but within clock-skew tolerance",
        )
    raise _refuse(Code.EXPIRED_SIGNATURE, "x-fs-timestamp is outside the replay window")


def check_age(timestamp: int, now: float) -> None:
    """Refuse a timestamp no configuration could accept, before any is loaded."""
    limit = _wire.REPLAY_WINDOW_SECONDS + _wire.CLOCK_SKEW_SECONDS
    if abs(int(now) - timestamp) > limit:
        raise _refuse(Code.EXPIRED_SIGNATURE, "x-fs-timestamp is outside the replay window")


def _body_hash(request: Request) -> str:
    if request.body_exempt:
        return _wire.STREAMING_BODY_HASH
    if not request.body:
        return _wire.EMPTY_BODY_SHA256
    if len(request.body) > _wire.MAX_BODY_BYTES:
        raise _refuse(
            Code.BODY_TOO_LARGE, f"request body exceeds the {_wire.MAX_BODY_BYTES}-byte limit"
        )
    return _wire.hash_body(request.body)


@dataclass(frozen=True)
class Headers:
    """The platform headers of a request, present and well formed."""

    signature: str
    kid: str
    request_id: str
    timestamp: int
    business_id: str
    backend_id: str
    environment: str
    route_id: str
    policy_version: str
    body_hash: str
    context: str


def read_headers(headers: Mapping[str, str]) -> Headers:
    """Read the platform headers of a request, refusing a missing or malformed one."""
    signature = headers.get(_wire.HEADER_SIGNATURE)
    if not signature:
        raise _refuse(Code.MISSING_SIGNATURE, "request is missing the x-fs-signature header")
    kid = headers.get(_wire.HEADER_KEY_ID)
    request_id = headers.get(_wire.HEADER_REQUEST_ID)
    timestamp_raw = headers.get(_wire.HEADER_TIMESTAMP)
    business_id = headers.get(_wire.HEADER_BUSINESS_ID)
    backend_id = headers.get(_wire.HEADER_BACKEND_ID)
    environment = headers.get(_wire.HEADER_ENVIRONMENT_ID)
    policy_version = headers.get(_wire.HEADER_POLICY_VERSION)
    signed_body_hash = headers.get(_wire.HEADER_BODY_HASH)
    if (
        not kid
        or not request_id
        or not timestamp_raw
        or not business_id
        or not backend_id
        or environment is None
        or policy_version is None
        or not signed_body_hash
    ):
        raise _refuse(
            Code.MALFORMED_SIGNATURE, "request is missing one or more required x-fs-* headers"
        )
    if not _INTEGER.fullmatch(timestamp_raw) or abs(int(timestamp_raw)) > _INT64_MAX:
        raise _refuse(Code.MALFORMED_SIGNATURE, "x-fs-timestamp is not an integer")
    return Headers(
        signature=signature,
        kid=kid,
        request_id=request_id,
        timestamp=int(timestamp_raw),
        business_id=business_id,
        backend_id=backend_id,
        environment=environment,
        route_id=headers.get(_wire.HEADER_ROUTE_ID) or "",
        policy_version=policy_version,
        body_hash=signed_body_hash,
        context=headers.get(_wire.HEADER_CONTEXT) or "",
    )


def _check_claims(signed: Headers, request: Request, config: Config, now: float) -> None:
    """Check what the headers claim against this request and this backend."""
    _check_timestamp(signed.timestamp, now, config)
    if signed.body_hash != _body_hash(request):
        raise _refuse(
            Code.BODY_HASH_MISMATCH, "recomputed body hash does not match the signed x-fs-body-hash"
        )
    if config.business_id and signed.business_id != config.business_id:
        raise _refuse(
            Code.ROUTE_MISMATCH, "signed business-id does not match this backend's business"
        )
    if config.backend_ids and signed.backend_id not in config.backend_ids:
        raise _refuse(Code.ROUTE_MISMATCH, "signed backend-id is not one this deployment serves")


def _check_signature(signed: Headers, request: Request, key: Ed25519PublicKey) -> None:
    canonical = _wire.canonical_string(
        method=request.method,
        path=request.path,
        query=request.raw_query,
        body_hash=signed.body_hash,
        request_id=signed.request_id,
        timestamp=signed.timestamp,
        business_id=signed.business_id,
        backend_id=signed.backend_id,
        route_id=signed.route_id,
        policy_version=signed.policy_version,
        context_hash=_wire.hash_body(_wire.to_bytes(signed.context)),
        environment_id=signed.environment,
    )
    try:
        valid = _wire.verify(canonical, signed.signature, key)
    except ValueError:
        raise _refuse(
            Code.MALFORMED_SIGNATURE, "x-fs-signature could not be decoded or verified"
        ) from None
    if not valid:
        raise _refuse(Code.BAD_SIGNATURE, "Ed25519 signature verification failed")


def _check_context(signed: Headers, config: Config) -> SignedContext | None:
    """Decode the caller context and check it belongs to this request."""
    environment_id = signed.environment or None
    context: SignedContext | None = None
    if signed.context:
        context = decode_context(signed.context)
        if context is None:
            raise _refuse(
                Code.CONTEXT_UNVERIFIED, "x-fs-context payload could not be parsed as a cv=2 claim"
            )
        if context.business_id != signed.business_id:
            raise _refuse(
                Code.CONTEXT_UNVERIFIED,
                "x-fs-context was minted for a different business than the signed request",
            )
        if not context._environment_matches(environment_id):
            raise _refuse(
                Code.ENVIRONMENT_MISMATCH,
                "the signed context disagrees with the signed environment header",
            )
    if not config.accepts.allows(environment_id):
        raise _refuse(
            Code.ENVIRONMENT_MISMATCH,
            "the request is for production, which this secret key does not serve"
            if environment_id is None
            else "the request is for an environment this secret key does not serve",
        )
    return context


class _Refresher:
    """Reloads the configuration at most once for one request."""

    def __init__(
        self,
        refresh: Callable[[], Config],
        limiter: RefreshLimiter,
        logger: logging.Logger,
        blocking: bool,
    ) -> None:
        self._refresh = refresh
        self._limiter = limiter
        self._logger = logger
        self._blocking = blocking
        self._result: list[Config | None] = []

    def __call__(self, limiter_key: str) -> Config | None:
        if not self._result:
            if not self._blocking:
                raise WouldBlock
            if not self._limiter.try_acquire(limiter_key):
                return None
            try:
                self._result.append(self._refresh())
            except FartherShoreError as error:
                self._logger.warning("configuration refresh failed: %s", error)
                self._result.append(None)
        return self._result[0]


def check(
    request: Request,
    signed: Headers,
    *,
    config: Config,
    key_for: Callable[[str], Ed25519PublicKey],
    refresh: Callable[[], Config],
    limiter: RefreshLimiter,
    age_seconds: Callable[[], float | None],
    now: float,
    logger: logging.Logger,
    blocking: bool,
) -> Checked:
    """Run every check that does not consume the request id.

    ``refresh`` reloads the configuration. It runs only after the signature
    has verified, so an unsigned request can never cause a platform call.
    With ``blocking`` false, :class:`WouldBlock` is raised in place of any
    network call.
    """
    _check_claims(signed, request, config, now)
    _check_signature(signed, request, key_for(signed.kid))
    context = _check_context(signed, config)

    # The environment and route checks share one configuration refresh.
    refresh_once = _Refresher(refresh, limiter, logger, blocking)
    environment_id = signed.environment or None
    label = config.environment(environment_id)
    if label is None:
        fresh = refresh_once(f"environment:{environment_id or 'production'}")
        label = fresh.environment(environment_id) if fresh is not None else None
        if label is None:
            raise _refuse(
                Code.ENVIRONMENT_UNKNOWN,
                "the signed environment is unknown after bootstrap refresh",
            )
    if not config.serves(label):
        raise _refuse(
            Code.ENVIRONMENT_MISMATCH,
            "this backend is not set up to serve the request's environment",
        )
    _check_route(signed.route_id, signed.policy_version, config, refresh_once, age_seconds, logger)

    return Checked(
        request_id=signed.request_id,
        business_id=signed.business_id,
        backend_id=signed.backend_id,
        route_id=signed.route_id,
        policy_version=signed.policy_version,
        timestamp=signed.timestamp,
        body_hash=signed.body_hash,
        environment=label,
        signed=context,
    )


def _check_route(
    route_id: str,
    policy_version: str,
    config: Config,
    refresh_once: Callable[[str], Config | None],
    age_seconds: Callable[[], float | None],
    logger: logging.Logger,
) -> None:
    """Refuse a route this backend does not serve.

    A newly released route reaches the gateway before this process next
    refreshes its configuration, so an unknown route, or a changed policy
    version, triggers one rate-limited refresh before the request is refused.
    """
    if not route_id:
        return
    known = config.route_ids
    stale = bool(policy_version) and policy_version != config.policy_version
    if route_id in known and not stale:
        return
    fresh = refresh_once(f"policy:{policy_version}" if route_id in known else f"route:{route_id}")
    if fresh is not None:
        known = fresh.route_ids
    if route_id in known:
        return
    age = age_seconds()
    logger.warning(
        "signed route-id %r is not served by this backend (signed policyVersion=%s, "
        "cached policyVersion=%s, bootstrap age=%s)",
        route_id,
        policy_version or "<none>",
        config.policy_version or "<unknown>",
        "<unknown>" if age is None else f"{round(age)}s",
    )
    raise FartherShoreError(
        Code.ROUTE_UNKNOWN,
        f"signed route-id {route_id!r} is not served by this backend",
        details={"routeId": route_id},
    )
