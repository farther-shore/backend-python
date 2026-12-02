"""Configuration and public keys loaded from the Farther Shore API."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Generic, TypeVar

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import _names, _wire
from ._environments import EnvironmentSelector, narrowing
from ._errors import FartherShoreError
from ._http import HTTPClient, HTTPRequest, HTTPResponse
from ._vocabulary import SECRET_KEY_ENV, EnvironmentKind, ErrorCode

BOOTSTRAP_PATH = "/v1/runtime/bootstrap"

BOOTSTRAP_TIMEOUT = 10.0
JWKS_TIMEOUT = 5.0

BOOTSTRAP_MIN_REFRESH = 30.0
BOOTSTRAP_MAX_STALE = 300.0

JWKS_CACHE_TTL = 300.0
JWKS_HARD_STALE = 900.0
JWKS_NEGATIVE_CACHE = 30.0
JWKS_MAX_NEGATIVE = 1000
# After a failed call the platform is left alone for this long, so traffic
# that arrives while it is down cannot turn into one platform call each.
FAILURE_BACKOFF = 5.0
# With fresh keys, a key id that is not among them is looked up at most this
# often, whatever the id.
JWKS_UNKNOWN_KEY_INTERVAL = 10.0

KNOWN_RUNTIME_CODES = frozenset(
    {
        ErrorCode.MISSING_SIGNATURE,
        ErrorCode.MALFORMED_SIGNATURE,
        ErrorCode.UNKNOWN_KEY_ID,
        ErrorCode.JWKS_UNAVAILABLE,
        ErrorCode.BAD_SIGNATURE,
        ErrorCode.BODY_HASH_MISMATCH,
        ErrorCode.ROUTE_MISMATCH,
        ErrorCode.CLOCK_SKEW,
        ErrorCode.EXPIRED_SIGNATURE,
        ErrorCode.REPLAYED_NONCE,
        ErrorCode.BODY_TOO_LARGE,
        ErrorCode.ENVIRONMENT_MISMATCH,
        ErrorCode.ENVIRONMENT_UNKNOWN,
        ErrorCode.MISSING_TOKEN,
        ErrorCode.INVALID_TOKEN,
        ErrorCode.CONTEXT_UNVERIFIED,
        ErrorCode.MEMBER_SUBJECT_REQUIRED,
        ErrorCode.SERVICE_SUBJECT_REQUIRED,
        ErrorCode.SURFACE_NOT_ALLOWED,
    }
)

T = TypeVar("T")
_ENVIRONMENT_KINDS = frozenset(kind.value for kind in EnvironmentKind)
# The key of "accepts" that says whether production is served.
_ACCEPTS_PRODUCTION = EnvironmentKind.PRODUCTION.value


class WouldBlock(Exception):
    """A network call is needed and the caller asked not to make one."""


@dataclass(frozen=True)
class Environment:
    """One of the business's environments.

    Attributes:
        id: The environment's id, or ``None`` for production.
        slug: Its URL-safe name.
        name: Its display name.
        kind: :attr:`EnvironmentKind.PRODUCTION` or :attr:`EnvironmentKind.PREVIEW`.
        branch: The branch a preview environment follows.
        is_production: Whether this is the production environment.
    """

    id: str | None
    slug: str
    name: str
    kind: EnvironmentKind
    branch: str | None = None

    @property
    def is_production(self) -> bool:
        """Whether this is the production environment."""
        return self.id is None


@dataclass(frozen=True)
class Accepts:
    production: bool = False
    all_non_production: bool = False
    non_production: frozenset[str] = frozenset()

    def allows(self, environment_id: str | None) -> bool:
        if environment_id is None:
            return self.production
        return self.all_non_production or environment_id in self.non_production


@dataclass(frozen=True)
class Metering:
    enabled: bool
    endpoint: str
    credential: str = field(repr=False)
    allowed_meters: frozenset[str]
    per_event_max: float
    # None when the platform did not say which routes declare post-stream billing.
    post_stream_route_ids: frozenset[str] | None


@dataclass(frozen=True)
class DeclaredRoute:
    id: str
    method: str
    path: str
    pending: bool


@dataclass(frozen=True)
class Config:
    environments: tuple[Environment, ...]
    business_id: str
    backend_id: str
    backend_ids: frozenset[str]
    surface_hash: str
    lock_version: int
    routes: tuple[DeclaredRoute, ...]
    scope: str
    accepts: Accepts
    jwks_url: str
    clock_skew_seconds: int
    replay_window_seconds: int
    metering: Metering
    route_ids: frozenset[str]
    policy_version: str
    refresh_after_seconds: float
    # The environments this client was told to serve, or None for every one
    # the key serves.
    only: frozenset[EnvironmentSelector] | None = None

    def serves(self, label: Environment) -> bool:
        """Whether the client's own ``environments`` setting admits this environment."""
        if self.only is None:
            return True
        return any(selector.admits(label.id, label.slug) for selector in self.only)

    def environment(self, environment_id: str | None) -> Environment | None:
        for label in self.environments:
            if label.id == environment_id:
                return label
        return None


def _invalid(message: str) -> FartherShoreError:
    return FartherShoreError(ErrorCode.JWKS_UNAVAILABLE, message)


def _parse_environments(raw: Any) -> tuple[Environment, ...]:
    problem = "bootstrap response must include valid environments"
    if not isinstance(raw, list):
        raise _invalid(problem)
    labels: list[Environment] = []
    seen: set[str | None] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid(problem)
        identifier, slug, name = item.get("id"), item.get("slug"), item.get("name")
        kind, branch = item.get("kind"), item.get("branch")
        if (
            not (identifier is None or (isinstance(identifier, str) and identifier))
            or not (isinstance(slug, str) and slug)
            or not (isinstance(name, str) and name)
            or not isinstance(kind, str)
            or kind not in _ENVIRONMENT_KINDS
            or (kind == EnvironmentKind.PRODUCTION) != (identifier is None)
            or not (branch is None or isinstance(branch, str))
            or identifier in seen
        ):
            raise _invalid(problem)
        seen.add(identifier)
        labels.append(
            Environment(
                id=identifier, slug=slug, name=name, kind=EnvironmentKind(kind), branch=branch
            )
        )
    return tuple(labels)


def _parse_accepts(environment: dict[str, Any]) -> Accepts:
    # The platform sends "accepts" with every bootstrap. Without it the SDK
    # fails closed: only a key whose scope is explicitly "all" accepts every
    # environment; any other accepts none.
    raw = environment.get("accepts")
    if raw is None:
        if environment.get("scope") == "all":
            return Accepts(production=True, all_non_production=True)
        return Accepts()
    non_production = raw.get("nonProduction")
    if isinstance(non_production, str):
        if non_production != "all":
            raise ValueError("unknown nonProduction value")
        return Accepts(production=raw.get(_ACCEPTS_PRODUCTION) is True, all_non_production=True)
    ids = non_production or []
    if not all(isinstance(item, str) for item in ids):
        raise ValueError("nonProduction must list environment ids")
    return Accepts(production=raw.get(_ACCEPTS_PRODUCTION) is True, non_production=frozenset(ids))


def _bounded_seconds(value: Any, limit: int) -> int:
    """Read a verification window, which may be shorter than the default but not longer.

    Request ids are remembered for the default windows.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= limit:
        return limit
    return int(value)


def parse_config(body: Any) -> Config:
    if not isinstance(body, dict):
        raise _invalid("bootstrap response is not a JSON object")
    try:
        backend_id = body["backend"]["id"]
        backend_ids = body.get("backendIds")
        if (
            not isinstance(backend_ids, list)
            or not backend_ids
            or any(not isinstance(item, str) or not item for item in backend_ids)
            or backend_id not in backend_ids
        ):
            raise _invalid("bootstrap response must include backendIds containing backend.id")
        lock = body.get("lock")
        version = None
        if isinstance(lock, dict):
            version = lock.get("lockVersion")
        if (
            not isinstance(lock, dict)
            or not (isinstance(lock.get("surfaceHash"), str) and lock["surfaceHash"])
            or isinstance(version, bool)
            or not isinstance(version, int)
            or version < 0
        ):
            raise _invalid("bootstrap response must include the route-surface lock")
        environments = _parse_environments(body.get("environments"))
        environment = body.get("environment") or {}
        verification = body["verification"]
        metering = body.get("metering") or {}
        post_stream = metering.get("postStreamRouteIds")
        refresh_after = body.get("refreshAfterSeconds")
        post_stream_route_ids = None
        if post_stream is not None:
            post_stream_route_ids = frozenset(post_stream)
        refresh_after_seconds = 0.0
        if isinstance(refresh_after, (int, float)):
            refresh_after_seconds = float(refresh_after)
        return Config(
            environments=environments,
            business_id=str(body["business"]["id"]),
            backend_id=backend_id,
            backend_ids=frozenset(backend_ids),
            surface_hash=lock["surfaceHash"],
            lock_version=version,
            routes=tuple(
                DeclaredRoute(
                    id=route["id"],
                    method=str(route.get("method") or ""),
                    path=str(route.get("path") or ""),
                    pending=route.get("pending") is True,
                )
                for route in body.get("routes") or ()
            ),
            scope=str(environment.get("scope") or ""),
            accepts=_parse_accepts(environment),
            jwks_url=str(verification["jwksUrl"]),
            clock_skew_seconds=_bounded_seconds(
                verification.get("clockSkewSeconds"), _wire.CLOCK_SKEW_SECONDS
            ),
            replay_window_seconds=_bounded_seconds(
                verification.get("replayWindowSeconds"), _wire.REPLAY_WINDOW_SECONDS
            ),
            metering=Metering(
                enabled=metering.get("enabled") is True,
                endpoint=str(metering.get("endpoint") or ""),
                credential=str(metering.get("credential") or ""),
                allowed_meters=frozenset(metering.get("allowedMeters") or ()),
                per_event_max=float(metering.get("perEventMax") or 0),
                post_stream_route_ids=post_stream_route_ids,
            ),
            route_ids=frozenset(route["id"] for route in body.get("routes") or ()),
            policy_version=str(body.get("policyVersion") or ""),
            refresh_after_seconds=max(refresh_after_seconds, BOOTSTRAP_MIN_REFRESH),
        )
    except FartherShoreError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise _invalid(f"bootstrap response is malformed: {error!r}") from None


class Flight(Generic[T]):
    """Shares one in-progress call between concurrent callers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: _Call[T] | None = None

    def do(self, fn: Callable[[], T]) -> T:
        with self._lock:
            call = self._current
            owner = call is None
            if call is None:
                call = self._current = _Call()
        if not owner:
            call.done.wait()
            if call.error is not None:
                raise call.error
            return call.value  # type: ignore[return-value]
        try:
            call.value = fn()
            return call.value
        except BaseException as error:
            call.error = error
            raise
        finally:
            with self._lock:
                self._current = None
            call.done.set()


class _Call(Generic[T]):
    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: T | None = None
        self.error: BaseException | None = None


def error_body(response: HTTPResponse) -> tuple[str, str]:
    """Return the platform's error code and message from an error response."""
    try:
        body = _wire.loads_strict(response.body)
        error = body["error"]
        code, message = error.get("code"), error.get("message")
    except (ValueError, KeyError, TypeError, AttributeError):
        return "", ""
    platform_code = ""
    if isinstance(code, str):
        platform_code = code
    platform_message = ""
    if isinstance(message, str):
        platform_message = message.strip()
    return platform_code, platform_message


class BootstrapClient:
    def __init__(
        self,
        *,
        secret_key: str,
        endpoint: str,
        request_body: bytes,
        transport: HTTPClient,
        now: Callable[[], float],
        environments: Any = None,
    ) -> None:
        self._only = narrowing(environments)
        self._secret_key = secret_key
        self._endpoint = endpoint
        self._request_body = request_body
        self._transport = transport
        self._now = now
        self._lock = threading.Lock()
        self._cached: Config | None = None
        self._fetched_at = 0.0
        self._failure: tuple[float, FartherShoreError, bool] | None = None
        self._flight: Flight[Config] = Flight()

    def get(self, *, blocking: bool = True) -> Config:
        with self._lock:
            cached = self._cached
            if cached is not None and self._now() - self._fetched_at < cached.refresh_after_seconds:
                return cached
        if not blocking:
            raise WouldBlock
        return self.refresh()

    def refresh(self) -> Config:
        """Force one fetch, shared by concurrent callers.

        For a few seconds after a failed fetch, the failure is answered again
        without calling the platform.
        """
        with self._lock:
            failure = self._failure
        if failure is not None and self._now() - failure[0] < FAILURE_BACKOFF:
            return self._after_failure(failure[1], fallback=failure[2])
        return self._flight.do(self._fetch)

    def _failed(self, error: FartherShoreError, *, fallback: bool) -> Config:
        with self._lock:
            self._failure = (self._now(), error, fallback)
        return self._after_failure(error, fallback=fallback)

    def _after_failure(self, error: FartherShoreError, *, fallback: bool) -> Config:
        """Serve the cached configuration while it may be, otherwise raise."""
        if fallback and self._has_cache():
            return self._cached_unless_hard_stale(error.message)
        raise error

    def peek(self) -> Config | None:
        """Return the configuration if it has been loaded, without loading it."""
        with self._lock:
            return self._cached

    def age_seconds(self) -> float | None:
        with self._lock:
            if self._cached is None:
                return None
            return max(0.0, self._now() - self._fetched_at)

    def _cached_unless_hard_stale(self, reason: str) -> Config:
        with self._lock:
            if self._cached is not None and self._now() - self._fetched_at < BOOTSTRAP_MAX_STALE:
                return self._cached
        raise FartherShoreError(
            ErrorCode.JWKS_UNAVAILABLE,
            f"bootstrap refresh failed with stale cached authorization metadata: {reason}",
        )

    def _has_cache(self) -> bool:
        with self._lock:
            return self._cached is not None

    def _fetch(self) -> Config:
        try:
            response = self._transport(
                HTTPRequest(
                    method=_names.METHOD_POST,
                    url=self._endpoint,
                    headers={
                        _names.HEADER_AUTHORIZATION: _names.BEARER + self._secret_key,
                        _names.HEADER_CONTENT_TYPE: _names.JSON,
                        _names.HEADER_ACCEPT: _names.JSON,
                    },
                    body=self._request_body,
                    timeout=BOOTSTRAP_TIMEOUT,
                )
            )
        except Exception as error:
            return self._failed(
                FartherShoreError(ErrorCode.JWKS_UNAVAILABLE, f"bootstrap request failed: {error}"),
                fallback=True,
            )

        if not 200 <= response.status <= 299:
            platform_code, message = error_body(response)
            code, detail = ErrorCode.JWKS_UNAVAILABLE, "no error body"
            if platform_code in KNOWN_RUNTIME_CODES:
                code, detail = ErrorCode(platform_code), message or platform_code
            elif platform_code:
                detail = f"{message or 'request failed'} (platform code: {platform_code})"
            elif message:
                detail = message
            if response.status in (401, 403):
                return self._failed(
                    FartherShoreError(
                        ErrorCode.INVALID_TOKEN,
                        f"{SECRET_KEY_ENV} was rejected by the platform "
                        f"(HTTP {response.status}): {detail}",
                    ),
                    fallback=False,
                )
            return self._failed(
                FartherShoreError(
                    code,
                    f"bootstrap returned HTTP {response.status}: {detail}",
                ),
                fallback=True,
            )
        try:
            body = _wire.loads_strict(response.body)
        except ValueError as error:
            raise _invalid(f"bootstrap response is not valid JSON: {error}") from None
        config = replace(parse_config(body), only=self._only)
        with self._lock:
            self._cached, self._fetched_at, self._failure = config, self._now(), None
        return config


class JWKSClient:
    """The gateway's public keys.

    A warm cache is used for five minutes. After that it is refreshed; if the
    refresh fails, the cached keys keep working until they are fifteen minutes
    old, and then every request is refused rather than trusting keys that may
    have been revoked.
    """

    def __init__(self, *, url: str, transport: HTTPClient, now: Callable[[], float]) -> None:
        self._url = url
        self._transport = transport
        self._now = now
        self._lock = threading.Lock()
        self._keys: dict[str, Ed25519PublicKey] = {}
        self._fetched_at = 0.0
        self._fetched = False
        self._negative: OrderedDict[str, float] = OrderedDict()
        self._failed_at: float | None = None
        self._failure = ""
        self._unknown_lookup_at: float | None = None
        self._flight: Flight[bool] = Flight()

    def get_key(self, kid: str, *, blocking: bool = True) -> Ed25519PublicKey:
        with self._lock:
            cached = self._keys.get(kid)
            if cached is not None and self._fetched and self._age() < JWKS_CACHE_TTL:
                return cached
            missed_at = self._negative.get(kid)
            if missed_at is not None and self._now() - missed_at < JWKS_NEGATIVE_CACHE:
                if cached is None:
                    raise self._unknown(kid)
                if self._age() >= JWKS_HARD_STALE:
                    raise self._hard_stale("cannot be refreshed")
                return cached
            fresh = self._fetched and self._age() < JWKS_CACHE_TTL
            looked_up = self._unknown_lookup_at
            if (
                fresh
                and looked_up is not None
                and self._now() - looked_up < JWKS_UNKNOWN_KEY_INTERVAL
            ):
                # Not looked up, so not remembered as missing: the next lookup
                # this id is due finds a key published in the meantime.
                raise self._unknown(kid)
            if fresh and blocking:
                self._unknown_lookup_at = self._now()
        if not blocking:
            raise WouldBlock
        read = self._flight.do(self._fetch)
        with self._lock:
            key = self._keys.get(kid)
            if key is not None:
                self._negative.pop(kid, None)
                return key
            if read:
                # Only a key set that was really read says the id is missing.
                self._remember_unknown(kid)
            raise self._unknown(kid)

    def _remember_unknown(self, kid: str) -> None:
        if kid not in self._negative:
            while len(self._negative) >= JWKS_MAX_NEGATIVE:
                self._negative.popitem(last=False)
        self._negative[kid] = self._now()

    def _age(self) -> float:
        return self._now() - self._fetched_at

    @staticmethod
    def _unknown(kid: str) -> FartherShoreError:
        return FartherShoreError(
            ErrorCode.UNKNOWN_KEY_ID, f"signing key {kid!r} is not present in the key set"
        )

    def _hard_stale(self, reason: str) -> FartherShoreError:
        return FartherShoreError(
            ErrorCode.JWKS_UNAVAILABLE,
            f"the gateway's key set is {int(self._age())}s old, past the "
            f"{int(JWKS_HARD_STALE)}s limit, and {reason}",
        )

    def _fetch(self) -> bool:
        with self._lock:
            failed_at = self._failed_at
            recent = failed_at is not None and self._now() - failed_at < FAILURE_BACKOFF
        if recent:
            self._serve_stale_or_raise(self._failure)
            return False
        try:
            keys = self._download()
        except Exception as error:
            with self._lock:
                self._failed_at, self._failure = self._now(), str(error)
            self._serve_stale_or_raise(str(error))
            return False
        with self._lock:
            self._keys, self._fetched_at, self._fetched = keys, self._now(), True
            self._failed_at = None
            for kid in keys:
                self._negative.pop(kid, None)
        return True

    def _serve_stale_or_raise(self, reason: str) -> None:
        """Keep serving cached keys while they may be trusted, otherwise raise."""
        with self._lock:
            if not self._fetched:
                raise FartherShoreError(
                    ErrorCode.JWKS_UNAVAILABLE,
                    f"the gateway's keys are unavailable on a cold cache: {reason}",
                )
            if self._age() >= JWKS_HARD_STALE:
                raise self._hard_stale(f"the refresh failed: {reason}")

    def _download(self) -> dict[str, Ed25519PublicKey]:
        response = self._transport(
            HTTPRequest(
                method=_names.METHOD_GET,
                url=self._url,
                headers={_names.HEADER_ACCEPT: _names.JSON},
                timeout=JWKS_TIMEOUT,
            )
        )
        if not 200 <= response.status <= 299:
            raise OSError(f"key endpoint returned HTTP {response.status}")
        document = _wire.loads_strict(response.body)
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise ValueError("key endpoint returned a malformed key set")
        keys: dict[str, Ed25519PublicKey] = {}
        for jwk in document["keys"]:
            if not isinstance(jwk, dict):
                continue
            kid = jwk.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            try:
                keys[kid] = _wire.public_key_from_jwk(jwk)
            except ValueError:
                continue
        return keys
