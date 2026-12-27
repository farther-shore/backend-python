from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from . import _names, _signing, _wire
from ._claims import SignedContext, decode_context
from ._errors import FartherShoreError
from ._nonce import RefreshLimiter
from ._platform import Config, Environment, WouldBlock
from ._usage import ResponseHeaders
from ._vocabulary import EnvironmentKind, ErrorCode
from ._warnings import _safe_warn


@dataclass(frozen=True)
class SignatureProof:
    """Proof that the gateway signed a request's headers.

    ``Client.check_signature`` returns it. Pass it as the ``proof`` of the
    same request once its body has been read.
    """

    _owner: object = field(repr=False)
    _method: str = field(repr=False)
    _path: str = field(repr=False)
    _raw_query: str = field(repr=False)
    _signed: object = field(repr=False)

    def covers(self, owner: object, request: IncomingRequest, signed: Headers) -> bool:
        """Return whether this proof is for exactly this request, from this client."""
        return (
            self._owner is owner
            and self._method == request.method
            and self._path == request.path
            and self._raw_query == request.raw_query
            and self._signed == signed
        )


@dataclass(frozen=True)
class IncomingRequest:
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
        proof: What ``Client.check_signature`` returned for this request, so
            its signature is not verified twice. A proof for another request
            is ignored.
    """

    method: str
    path: str
    raw_query: str = ""
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes | None = field(default=None, repr=False)
    body_exempt: bool = False
    response: ResponseHeaders | None = None
    proof: SignatureProof | None = field(default=None, repr=False)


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
    environment_epoch: int
    report_url: str
    environment: Environment
    signed: SignedContext | None


def _refuse(code: ErrorCode, message: str) -> FartherShoreError:
    return FartherShoreError(code, message)


def _body_hash(request: IncomingRequest) -> str:
    if request.body_exempt:
        return _wire.STREAMING_BODY_HASH
    if not request.body:
        return _wire.EMPTY_BODY_SHA256
    if len(request.body) > _wire.MAX_BODY_BYTES:
        raise _refuse(
            ErrorCode.BODY_TOO_LARGE, f"request body exceeds the {_wire.MAX_BODY_BYTES}-byte limit"
        )
    return _wire.hash_body(request.body)


@dataclass(frozen=True)
class Headers:
    """The platform headers of a request, present and well formed."""

    signature: str
    certificate: str
    key_ids: tuple[str, ...]
    request_id: str
    timestamp: int
    business_id: str
    backend_id: str
    environment: str
    environment_epoch: int
    report_url: str
    route_id: str
    policy_version: str
    body_hash: str
    context: str


def read_headers(headers: Mapping[str, str]) -> Headers:
    """Read the platform headers of a request, refusing a missing or malformed one."""
    signature = headers.get(_names.HEADER_SIGNATURE)
    if not signature:
        raise _refuse(
            ErrorCode.MISSING_SIGNATURE, f"request is missing the {_names.HEADER_SIGNATURE} header"
        )

    def required(name: str) -> str:
        value = headers.get(name)
        if not value:
            raise _refuse(ErrorCode.MALFORMED_SIGNATURE, f"request is missing the {name} header")
        return value

    # Production is signed as an empty environment id, and a policy version
    # may be empty too, but both headers are always sent.
    environment = headers.get(_names.HEADER_ENVIRONMENT_ID)
    policy_version = headers.get(_names.HEADER_POLICY_VERSION)
    if environment is None or policy_version is None:
        raise _refuse(
            ErrorCode.MALFORMED_SIGNATURE, "request is missing one or more required x-fs-* headers"
        )
    certificate = required(_names.HEADER_CERTIFICATE)
    key_ids = required(_names.HEADER_KEY_IDS)
    environment_epoch = required(_names.HEADER_ENVIRONMENT_EPOCH)
    timestamp = required(_names.HEADER_TIMESTAMP)
    report_url = required(_names.HEADER_REPORT_URL)
    try:
        epoch = _signing.parse_integer(environment_epoch)
        if epoch < 1:
            raise ValueError("an epoch starts at 1")
        _signing.check_report_url(report_url)
        return Headers(
            signature=signature,
            certificate=certificate,
            key_ids=_signing.parse_key_ids(key_ids),
            request_id=required(_names.HEADER_REQUEST_ID),
            timestamp=_signing.parse_integer(timestamp),
            business_id=required(_names.HEADER_BUSINESS_ID),
            backend_id=required(_names.HEADER_BACKEND_ID),
            environment=environment,
            environment_epoch=epoch,
            report_url=report_url,
            route_id=headers.get(_names.HEADER_ROUTE_ID) or "",
            policy_version=policy_version,
            body_hash=required(_names.HEADER_BODY_HASH),
            context=headers.get(_names.HEADER_CONTEXT) or "",
        )
    except ValueError:
        raise _refuse(
            ErrorCode.MALFORMED_SIGNATURE, "one or more x-fs-* headers are malformed"
        ) from None


def _context_hash(context: str) -> str:
    try:
        return _wire.hash_body(_wire.to_bytes(context))
    except ValueError:
        # Text no server could have read off the wire, so nothing was signed.
        raise _refuse(ErrorCode.MALFORMED_SIGNATURE, "x-fs-context is malformed") from None


def _check_signature(
    signed: Headers,
    request: IncomingRequest,
    body_hash: str,
    *,
    key_id: str,
    roots: Sequence[_signing.PlatformRoot],
    now: float,
) -> None:
    try:
        _signing.verify_signed(
            _signing.RequestClaims(
                method=request.method,
                path=request.path,
                query=request.raw_query,
                body_hash=signed.body_hash,
                request_id=signed.request_id,
                timestamp=signed.timestamp,
                business_id=signed.business_id,
                backend_id=signed.backend_id,
                environment_id=signed.environment,
                environment_epoch=signed.environment_epoch,
                route_id=signed.route_id,
                policy_version=signed.policy_version,
                context_hash=_context_hash(signed.context),
                key_ids=signed.key_ids,
                report_url=signed.report_url,
            ),
            certificate=signed.certificate,
            signature=signed.signature,
            body_hash=body_hash,
            key_id=key_id,
            roots=roots,
            now=now,
        )
    except _signing.SignatureRefused as refused:
        raise _signature_refused(refused) from None


def _signature_refused(refused: _signing.SignatureRefused) -> FartherShoreError:
    details = {}
    if refused.reason is not None:
        details[_names.FIELD_REASON] = refused.reason.value
    return FartherShoreError(refused.code, refused.message, details=details)


def _check_still_current(signed: Headers, now: float) -> None:
    """Refuse a proven request that went stale while its body arrived."""
    try:
        _signing.check_still_current(signed.certificate, signed.timestamp, now)
    except _signing.SignatureRefused as refused:
        raise _signature_refused(refused) from None


def _check_business(signed: Headers, config: Config) -> None:
    if signed.business_id != config.identity.business_id:
        raise _refuse(
            ErrorCode.ROUTE_MISMATCH, "signed business-id does not match this backend's business"
        )


def prove(
    request: IncomingRequest,
    signed: Headers,
    *,
    config: Config,
    key_id: str,
    roots: Sequence[_signing.PlatformRoot],
    now: float,
) -> None:
    """Check the signature from the headers alone, before any body is read.

    It runs the checks :func:`check` starts with, in the same order, so a
    request is refused with the same code either way. The signature covers
    the signed body hash, which :func:`check` then compares with the body.
    """
    _check_business(signed, config)
    _check_signature(signed, request, signed.body_hash, key_id=key_id, roots=roots, now=now)


def _check_deployment(signed: Headers, config: Config) -> None:
    """Refuse a request for another backend or environment than this process's own.

    A client is one deployment for its whole life, so nothing is refreshed
    here: no answer from the platform could make the request acceptable.
    """
    identity = config.identity
    if signed.backend_id != identity.backend_id:
        raise _refuse(ErrorCode.ROUTE_MISMATCH, "signed backend-id is not this backend")
    if identity.exact and (signed.environment or None) != identity.environment_id:
        raise _refuse(
            ErrorCode.ENVIRONMENT_MISMATCH, "the request is for another environment than this one"
        )
    if identity.environment_epoch not in (None, signed.environment_epoch):
        raise _refuse(
            ErrorCode.ENVIRONMENT_MISMATCH,
            "the request is for another version of this environment, which was deleted and "
            "created again",
        )


def _check_context(signed: Headers) -> SignedContext | None:
    """Decode the caller context and check it belongs to this request."""
    if not signed.context:
        return None
    context = decode_context(signed.context)
    if context is None:
        raise _refuse(
            ErrorCode.CONTEXT_UNVERIFIED,
            "x-fs-context payload could not be parsed as a cv=2 claim",
        )
    if context.business_id != signed.business_id:
        raise _refuse(
            ErrorCode.CONTEXT_UNVERIFIED,
            "x-fs-context was minted for a different business than the signed request",
        )
    if not context._environment_matches(signed.environment or None):
        raise _refuse(
            ErrorCode.ENVIRONMENT_MISMATCH,
            "the signed context disagrees with the signed environment header",
        )
    return context


def _not_served(environment_id: str | None) -> str:
    if environment_id is None:
        return "the request is for production, which this secret key does not serve"
    return "the request is for an environment this secret key does not serve"


class _Refresher:
    """Reloads the configuration at most once for one request."""

    def __init__(
        self, refresh: Callable[[bool], Config], limiter: RefreshLimiter, blocking: bool
    ) -> None:
        self._refresh = refresh
        self._limiter = limiter
        self._blocking = blocking
        self._result: Config | None = None

    def __call__(self, limiter_key: str, *, needed: bool = True) -> Config | None:
        """Return the newest configuration, or ``None`` when it was asked for too recently.

        Raises:
            FartherShoreError: No configuration may be used any more, so the
                request is refused whether or not it needed a new one.
        """
        if self._result is None:
            if not self._blocking:
                raise WouldBlock
            if not self._limiter.try_acquire(limiter_key):
                return None
            self._result = self._refresh(needed)
        return self._result


def check(
    request: IncomingRequest,
    signed: Headers,
    *,
    config: Config,
    key_id: str,
    roots: Sequence[_signing.PlatformRoot],
    refresh: Callable[[bool], Config],
    limiter: RefreshLimiter,
    age_seconds: Callable[[], float | None],
    now: float,
    logger: logging.Logger,
    blocking: bool,
    proven: bool = False,
) -> Checked:
    """Run every check that does not consume the request id.

    ``proven`` says :func:`prove` already accepted this request's signature,
    which leaves the body to compare with the hash that was signed, and both
    clocks to read again: a body can arrive after the window has closed.

    ``refresh`` reloads the configuration, and is told whether the request
    cannot be served without the new one. It runs only after the signature
    has verified, so an unsigned request can never cause a platform call.
    With ``blocking`` false, :class:`WouldBlock` is raised in place of any
    network call.
    """
    body_hash = _body_hash(request)
    _check_business(signed, config)
    if not proven:
        _check_signature(signed, request, body_hash, key_id=key_id, roots=roots, now=now)
    else:
        _check_still_current(signed, now)
        if signed.body_hash != body_hash:
            raise _refuse(ErrorCode.BODY_HASH_MISMATCH, _signing.BODY_HASH_MISMATCH_MESSAGE)
    context = _check_context(signed)
    _check_deployment(signed, config)
    environment_id = signed.environment or None
    if not config.accepts.allows(environment_id):
        raise _refuse(ErrorCode.ENVIRONMENT_MISMATCH, _not_served(environment_id))

    # The environment and route checks share one configuration refresh.
    refresh_once = _Refresher(refresh, limiter, blocking)
    newest, label = config, config.environment(environment_id)
    if label is None and not config.identity.exact:
        fresh = refresh_once(f"environment:{environment_id or EnvironmentKind.PRODUCTION.value}")
        if fresh is not None:
            newest, label = fresh, fresh.environment(environment_id)
    if label is None:
        raise _refuse(
            ErrorCode.ENVIRONMENT_UNKNOWN, "the business has no environment the request names"
        )
    if not newest.serves(label):
        raise _refuse(
            ErrorCode.ENVIRONMENT_MISMATCH,
            "this backend is not set up to serve the request's environment, or the preview "
            "name it was given fits more than one",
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
        environment_epoch=signed.environment_epoch,
        report_url=signed.report_url,
        environment=label,
        signed=context,
    )


def _check_route(
    route_id: str,
    policy_version: str,
    config: Config,
    refresh_once: _Refresher,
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
    limiter_key = f"route:{route_id}"
    if route_id in known:
        limiter_key = f"policy:{policy_version}"
    fresh = refresh_once(limiter_key, needed=route_id not in known)
    if fresh is not None:
        known = fresh.route_ids
    if route_id in known:
        return
    age = age_seconds()
    shown_age = "<unknown>"
    if age is not None:
        shown_age = f"{round(age)}s"
    _safe_warn(
        logger.warning,
        "signed route-id %r is not served by this backend (signed policyVersion=%s, "
        "cached policyVersion=%s, bootstrap age=%s)",
        route_id,
        policy_version or "<none>",
        config.policy_version or "<unknown>",
        shown_age,
    )
    raise FartherShoreError(
        ErrorCode.ROUTE_UNKNOWN,
        f"signed route-id {route_id!r} is not served by this backend",
        details={"routeId": route_id},
    )


def consume(seen: object) -> None:
    """Refuse a request whose id was seen before, or could not be remembered."""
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
