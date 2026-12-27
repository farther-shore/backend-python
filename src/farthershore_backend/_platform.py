"""Configuration loaded from the Farther Shore API."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final

from . import _names, _wire
from ._environments import EnvironmentSelector
from ._errors import FartherShoreError
from ._flight import Flight
from ._fork import renew_after_fork
from ._http import HTTPClient, HTTPRequest, HTTPResponse
from ._vocabulary import SECRET_KEY_ENV, EnvironmentKind, ErrorCode

BOOTSTRAP_PATH = "/v1/runtime/bootstrap"

# How long a load may take, in seconds, and how long a request waits for one it
# cannot do without.
LOAD_DEADLINE: Final = 10.0
# How long a request waits for a load while the cached configuration will do.
# The load goes on without it.
REFRESH_DEADLINE: Final = 2.0
# How long after a failed due refresh the next one waits. It only spares
# requests the wait: nothing depends on it being remembered.
REFRESH_PAUSE: Final = 30.0
# With nothing usable to serve, a failure is answered again for this long, so
# traffic that arrives while the platform is down is not one call each.
FAILURE_PAUSE: Final = 5.0

BOOTSTRAP_MIN_REFRESH: Final = 30.0
# How long past its due refresh a configuration may be used while refreshing
# keeps failing.
BOOTSTRAP_MAX_STALE: Final = 300.0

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

_ENVIRONMENT_KINDS = frozenset(kind.value for kind in EnvironmentKind)
# The key of "accepts" that says whether production is served.
_ACCEPTS_PRODUCTION = EnvironmentKind.PRODUCTION.value
# How the scope of a key for named environments starts.
_SCOPE_ENVIRONMENT = "env:"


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
class Identity:
    """The deployment a client is: its business, its backend and, when known, its environment.

    Attributes:
        exact: Whether the client is for the one environment ``environment_id``.
        environment_epoch: The version of that environment. An environment
            deleted and created again under its old name has another one.
    """

    business_id: str
    backend_id: str
    exact: bool
    environment_id: str | None
    environment_epoch: int | None

    def holds(self, later: Identity) -> bool:
        """Whether a configuration loaded later is still for this deployment."""
        return (
            later.business_id == self.business_id
            and later.backend_id == self.backend_id
            and (not self.exact or (later.exact and later.environment_id == self.environment_id))
            and self.environment_epoch in (None, later.environment_epoch)
        )


@dataclass(frozen=True)
class Config:
    environments: tuple[Environment, ...]
    identity: Identity
    surface_hash: str
    lock_version: int
    routes: tuple[DeclaredRoute, ...]
    scope: str
    accepts: Accepts
    metering: Metering
    route_ids: frozenset[str]
    policy_version: str
    refresh_after_seconds: float
    # The environment this client was told to serve, or None for every one the
    # key serves.
    selector: EnvironmentSelector | None = None
    # Whether the platform looked the selector's name up, for a client that also
    # names its backend.
    resolved: bool = False

    def serves(self, label: Environment) -> bool:
        """Whether this client is for this environment."""
        if self.identity.exact and label.id != self.identity.environment_id:
            return False
        if self.selector is None:
            return True
        if self.resolved:
            # The identity above is the environment the platform answered. Its
            # name is not compared again: the platform knows names the label
            # does not carry, such as a pull request's.
            return self.selector.selects_kind_of(label.id)
        # A name that fits two environments selects neither.
        fitting = [
            item
            for item in self.environments
            if self.selector.selects(item.id, item.slug, item.name)
        ]
        return len(fitting) <= 1 and self.selector.selects(label.id, label.slug, label.name)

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


def _parse_identity(
    business_id: str, backend_id: str, environment: dict[str, Any], *, targeted: bool
) -> Identity:
    """Read which deployment the configuration is for.

    The environment is exact when the client asked for one, when the platform
    states its epoch, and when the key's own scope is one environment.
    """
    epoch = environment.get("epoch")
    if epoch is not None and (isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1):
        raise _invalid("bootstrap response has a malformed environment epoch")
    scope = str(environment.get("scope") or "")
    exact, environment_id = False, None
    if targeted or epoch is not None or scope.startswith(_SCOPE_ENVIRONMENT):
        exact, environment_id = True, environment["id"]
    elif scope == EnvironmentKind.PRODUCTION.value:
        exact = True
    if not (environment_id is None or (isinstance(environment_id, str) and environment_id)):
        raise _invalid("bootstrap response has a malformed environment id")
    return Identity(
        business_id=business_id,
        backend_id=backend_id,
        exact=exact,
        environment_id=environment_id,
        environment_epoch=epoch,
    )


def parse_config(body: Any, *, targeted: bool = False) -> Config:
    """Read the platform's configuration. ``targeted`` says the client asked for one deployment."""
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
            identity=_parse_identity(
                str(body["business"]["id"]), backend_id, environment, targeted=targeted
            ),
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
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as error:
        raise _invalid(f"bootstrap response is malformed: {error!r}") from None


def error_body(response: HTTPResponse) -> tuple[str, str]:
    """Return the platform's error code and message from an error response."""
    try:
        body = _wire.loads_strict(response.body)
        error = body["error"]
        code, message = error.get("code"), error.get("message")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return "", ""
    platform_code = ""
    if isinstance(code, str):
        platform_code = code
    platform_message = ""
    if isinstance(message, str):
        platform_message = message.strip()
    return platform_code, platform_message


@dataclass(frozen=True)
class _Failure:
    error: FartherShoreError
    # Whether the platform decided it, by rejecting the key or answering for
    # another deployment. Nothing is served after that until a load succeeds.
    decided: bool = False


class BootstrapClient:
    def __init__(
        self,
        *,
        secret_key: str,
        endpoint: str,
        request_body: bytes,
        transport: HTTPClient,
        now: Callable[[], float],
        selector: EnvironmentSelector | None = None,
        targeted: bool = False,
    ) -> None:
        self._selector = selector
        self._targeted = targeted
        self._secret_key = secret_key
        self._endpoint = endpoint
        self._request_body = request_body
        self._transport = transport
        self._now = now
        self._lock = threading.RLock()
        self._cached: Config | None = None
        self._fetched_at = 0.0
        self._failure: _Failure | None = None
        self._failed_at = 0.0
        # When a due refresh may be tried again.
        self._resume_at = 0.0
        self._flight: Flight[Config | _Failure] = Flight(
            self._fetch, keep=self._keep, limit=LOAD_DEADLINE
        )
        renew_after_fork(self)

    def renew(self) -> None:
        """Replace the lock in a forked process."""
        self._lock = threading.RLock()

    def get(self, *, blocking: bool = True) -> Config:
        """Return the configuration, loading or refreshing it when it is due.

        Raises:
            FartherShoreError: There is no configuration to use.
            WouldBlock: A load is needed and ``blocking`` is false.
        """
        settled = self._settled()
        if settled is not None:
            return settled
        if not blocking:
            raise WouldBlock
        return self._load(self._patience(), unless=self._settled)

    def refresh(self, needed: bool = True) -> Config:
        """Load the configuration, whether or not a refresh is due.

        ``needed`` is false when the request that asks can be served without
        the new one, and so must not wait long for it.
        """
        wait = LOAD_DEADLINE
        if not needed:
            wait = self._patience()
        return self._load(wait, unless=self._standing)

    def _patience(self) -> float:
        """How long a request waits that can go on with the cached configuration, if any."""
        if self._usable() is None:
            return LOAD_DEADLINE
        return REFRESH_DEADLINE

    def _load(self, wait: float, *, unless: Callable[[], Config | None]) -> Config:
        try:
            outcome = self._flight.do(wait, unless=unless)
        except (TimeoutError, RuntimeError) as error:
            outcome = self._failed(_Failure(_invalid(f"bootstrap request failed: {error}")))
        if isinstance(outcome, Config):
            return outcome
        return self._despite(outcome)

    def _settled(self) -> Config | None:
        """Return the configuration to use without calling the platform, if there is one."""
        with self._lock:
            usable = self._usable()
            if usable is not None:
                now = self._now()
                fresh = now - self._fetched_at < usable.refresh_after_seconds
                if fresh or now < self._resume_at:
                    return usable
            return self._standing()

    def _standing(self) -> Config | None:
        """Raise a recent failure again when nothing can stand in for it."""
        with self._lock:
            failure = self._failure
            if (
                failure is not None
                and self._now() - self._failed_at < FAILURE_PAUSE
                and self._usable() is None
            ):
                return self._despite(failure)
        return None

    def _usable(self) -> Config | None:
        """Return the cached configuration, if requests may be served with it."""
        with self._lock:
            cached = self._cached
            if cached is None or (self._failure is not None and self._failure.decided):
                return None
            if self._now() - self._fetched_at < cached.refresh_after_seconds + BOOTSTRAP_MAX_STALE:
                return cached
        return None

    def _failed(self, failure: _Failure) -> _Failure:
        with self._lock:
            standing = self._failure
            if standing is not None and standing.decided and not failure.decided:
                # An outage does not undo what the platform decided before it.
                failure = standing
            now, cached = self._now(), self._cached
            self._failure, self._failed_at = failure, now
            if cached is not None and now - self._fetched_at >= cached.refresh_after_seconds:
                self._resume_at = now + REFRESH_PAUSE
            return failure

    def _keep(self, outcome: Config | _Failure) -> Config | _Failure:
        """Record what a load brought."""
        if isinstance(outcome, _Failure):
            return self._failed(outcome)
        with self._lock:
            pinned = self._cached
            if pinned is None or pinned.identity.holds(outcome.identity):
                if pinned is not None:
                    outcome = replace(outcome, identity=pinned.identity)
                self._cached, self._fetched_at, self._failure = outcome, self._now(), None
                self._resume_at = 0.0
                return outcome
        # A process is one deployment for its whole life. The configuration that
        # is not for it is never stored.
        return self._failed(
            _Failure(
                FartherShoreError(
                    ErrorCode.ENVIRONMENT_MISMATCH,
                    "the platform's configuration is now for another business, backend or "
                    "environment than this process started with; restart it to serve that one",
                ),
                decided=True,
            )
        )

    def _despite(self, failure: _Failure) -> Config:
        """Return the cached configuration while it is usable, otherwise raise."""
        usable = self._usable()
        if usable is not None:
            return usable
        if failure.decided or self.peek() is None:
            raise failure.error
        raise FartherShoreError(
            ErrorCode.JWKS_UNAVAILABLE,
            "bootstrap refresh failed with stale cached authorization metadata: "
            f"{failure.error.message}",
        )

    def peek(self) -> Config | None:
        """Return the configuration if it has been loaded, without loading it."""
        with self._lock:
            return self._cached

    def age_seconds(self) -> float | None:
        with self._lock:
            if self._cached is None:
                return None
            return max(0.0, self._now() - self._fetched_at)

    def _fetch(self) -> Config | _Failure:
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
                    timeout=LOAD_DEADLINE,
                )
            )
        except Exception as error:
            return _Failure(_invalid(f"bootstrap request failed: {error}"))

        if not 200 <= response.status <= 299:
            return _refused(response)
        try:
            body = _wire.loads_strict(response.body)
        except (ValueError, RecursionError) as error:
            return _Failure(_invalid(f"bootstrap response is not valid JSON: {error}"))
        try:
            parsed = parse_config(body, targeted=self._targeted)
        except FartherShoreError as error:
            return _Failure(error)
        return replace(parsed, selector=self._selector, resolved=self._targeted)


def _refused(response: HTTPResponse) -> _Failure:
    platform_code, message = error_body(response)
    code, detail = ErrorCode.JWKS_UNAVAILABLE, "no error body"
    if platform_code in KNOWN_RUNTIME_CODES:
        code, detail = ErrorCode(platform_code), message or platform_code
    elif platform_code:
        detail = f"{message or 'request failed'} (platform code: {platform_code})"
    elif message:
        detail = message
    if response.status in (401, 403):
        rejected = FartherShoreError(
            ErrorCode.INVALID_TOKEN,
            f"{SECRET_KEY_ENV} was rejected by the platform (HTTP {response.status}): {detail}",
        )
        return _Failure(rejected, decided=True)
    return _Failure(FartherShoreError(code, f"bootstrap returned HTTP {response.status}: {detail}"))
