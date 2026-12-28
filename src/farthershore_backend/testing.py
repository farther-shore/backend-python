"""Helpers for testing a backend that uses the Farther Shore SDK.

A :class:`FakePlatform` stands in for Farther Shore. It serves the
configuration the SDK loads, signs requests and webhooks the way the platform
does under a root of its own, and records the usage the backend reports and
the events it tracks. Nothing touches the network::

    from farthershore_backend.testing import FakePlatform, member

    def test_create_widget():
        platform = FakePlatform()
        app = create_app(platform.client())

        body = b'{"name": "a"}'
        headers = platform.sign(
            "POST", "/v1/widgets", body=body, caller=member("org_1", "mem_1", "widgets:write")
        )
        response = app.test_client().post("/v1/widgets", data=body, headers=headers)

        assert response.status_code == 200
        assert platform.header_usage(response.headers) == {"widgets": {"widgets": 1}}
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from . import _names, _signing, _wire
from ._client import Client
from ._http import HTTPRequest, HTTPResponse
from ._platform import BOOTSTRAP_PATH, Environment
from ._testing_answers import error, reply, usage_of
from ._testing_events import Tracked, TrackedEvent, is_events_report
from ._testing_keys import PlatformKeys
from ._vocabulary import EnvironmentKind, ErrorCode, SubjectKind, WebhookEventType

__all__ = [
    "Caller",
    "FakePlatform",
    "Report",
    "SignedWebhook",
    "TrackedEvent",
    "member",
    "service",
]

_POLICY_VERSION = "pv_1"
_REPORTS_PATH = "/_fs/usage/reports"
_METERING_PATH = "/v1/metering/events"


@dataclass(frozen=True)
class Caller:
    """The caller a request is signed for. Build one with :func:`member` or :func:`service`."""

    claims: Mapping[str, Any]


def _claims(
    org_id: str, subject: str, kind: SubjectKind, permissions: Sequence[str]
) -> dict[str, Any]:
    return {
        "cv": 2,
        "sub": subject,
        "org": org_id,
        "compiledPlanId": "plan_test",
        "subscriptionId": "sub_test",
        "subscriberId": org_id,
        "environmentId": None,
        "subjectKey": f"{kind.value}:{subject}",
        "subjectKind": kind.value,
        "permissions": list(permissions),
    }


def member(org_id: str, member_id: str, *permissions: str) -> Caller:
    """A member of a customer organization, holding the given permissions."""
    return Caller(_claims(org_id, member_id, SubjectKind.MEMBER, permissions))


def service(org_id: str, service_account_id: str, key_id: str, *permissions: str) -> Caller:
    """A service account of a customer organization, holding the given permissions."""
    return Caller(
        {
            **_claims(org_id, service_account_id, SubjectKind.SERVICE, permissions),
            "client_id": key_id,
            "serviceAccountId": service_account_id,
        }
    )


@dataclass(frozen=True)
class Report:
    """Usage the backend delivered after a response had started.

    Attributes:
        request_id: The request the usage belongs to.
        subscription_id: The subscription it is billed to.
        usage: The measurements, keyed by meter and then by measure.
        units_consumed: The usage units reported, if any.
    """

    request_id: str
    subscription_id: str
    usage: Mapping[str, Mapping[str, int]]
    units_consumed: Mapping[str, str] | None = None


@dataclass(frozen=True)
class SignedWebhook:
    """A webhook delivery signed the way the platform signs it.

    Attributes:
        id: The delivery id.
        body: The exact bytes to POST to ``/_fs/webhooks``.
        headers: The headers to send with it.
    """

    id: str
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


class FakePlatform:
    """A stand-in for Farther Shore, for tests.

    Attributes:
        secret_key: The secret key the platform accepts.
        business_id: The business it serves.
        backend_id: The backend it serves.
        backend_slug: That backend's slug. Set it to the one your app passes
            as ``Client(backend=...)``.
        route_id: The route requests are signed for by default.
        environment_epoch: The version of every environment, which requests
            are signed with. Raise it to model an environment that was
            deleted and created again.
        report_url: The address requests are signed with for usage reported
            later.

    Args:
        signing_seed: Bytes to derive the signing keys from. Give the same
            seed to a platform in another process, such as a server started
            by the test, so requests signed here verify there.
    """

    secret_key = "fsrt_test_fakeplatform"
    business_id = "biz_test"
    backend_id = "be_test"
    backend_slug = "backend"
    route_id = "route_test"
    environment_epoch = 1
    url = "http://farthershore.test"
    report_url = "https://api.farthershore.test" + _REPORTS_PATH

    def __init__(self, *, signing_seed: bytes | None = None) -> None:
        self._keys = PlatformKeys(signing_seed)
        self._lock = threading.Lock()
        self._reports: list[Report] = []
        self._events = Tracked()
        self._fail = 0
        self._previews: list[Environment] = []
        self._served: tuple[Environment, ...] | None = None

    @property
    def trusted_roots(self) -> tuple[_signing.PlatformRoot, ...]:
        """The root this platform signs under, for ``Client(trusted_roots=...)``.

        :meth:`client` passes it for you.
        """
        return (self._keys.root,)

    @property
    def key_id(self) -> str:
        """The id of :attr:`secret_key`, which requests are signed for by default."""
        return _signing.secret_key_id(self.secret_key)

    @property
    def production(self) -> Environment:
        """The production environment."""
        return _PRODUCTION_LABEL

    def preview(
        self, slug: str, *, branch: str | None = None, name: str | None = None
    ) -> Environment:
        """Add a preview environment to the business and return its label.

        Pass the label to :meth:`sign` and :meth:`sign_webhook` to sign for
        that environment. Add previews before the client's first request, or
        the client learns of them on its next configuration refresh.

        Args:
            slug: The preview's URL-safe name.
            branch: The branch it follows, if any.
            name: Its display name. Defaults to the slug.
        """
        label = Environment(
            id=f"env_{slug}",
            slug=slug,
            name=name or slug,
            kind=EnvironmentKind.PREVIEW,
            branch=branch,
        )
        with self._lock:
            self._previews.append(label)
        return label

    def serve_only(self, *environments: Environment) -> None:
        """Narrow the secret key's scope to the given environments.

        By default the key serves production and every preview. Call this
        before creating the client.
        """
        with self._lock:
            self._served = environments

    def client(self, **options: Any) -> Client:
        """Return an SDK client that talks to this platform.

        Keyword arguments are passed to
        :class:`~farthershore_backend.Client` and override the platform's
        own.
        """
        settings: dict[str, Any] = {
            "secret_key": self.secret_key,
            "api_url": self.url,
            "http_client": self.transport,
            "trusted_roots": self.trusted_roots,
        }
        settings.update(options)
        return Client(**settings)

    @property
    def reports(self) -> list[Report]:
        """The usage delivered after responses had started, oldest first."""
        with self._lock:
            return list(self._reports)

    @property
    def tracked(self) -> list[TrackedEvent]:
        """The events the backend tracked, as they arrived.

        An event a request tracked is sent in the background: call ``flush``
        on the client first. Each event goes on a call of its own, so two
        tracked by one request can arrive in either order. Each names its
        customer and, when a request tracked it, the request. An event is
        listed once per id, as the platform counts it: tracking the same name
        and ``dedupe_key`` for the same customer again adds nothing.
        """
        return self._events.listed()

    def fail_next_reports(self, count: int) -> None:
        """Make the next ``count`` deliveries of usage or events fail with HTTP 503."""
        with self._lock:
            self._fail = count

    def sign(
        self,
        method: str,
        url: str,
        *,
        body: bytes = b"",
        content_type: str | None = None,
        caller: Caller | None = None,
        signed_body: bytes | None = None,
        request_id: str | None = None,
        route_id: str | None = None,
        at: float | None = None,
        environment: Environment | None = None,
        backend_id: str | None = None,
        key_ids: Sequence[str] | None = None,
        environment_epoch: int | None = None,
        report_url: str | None = None,
        sent_as: str | None = None,
    ) -> dict[str, str]:
        """Return the headers the gateway adds, so a request passes verification.

        Send them with the request, unchanged. With no ``caller`` the request
        carries no caller.

        Args:
            method: The request method.
            url: The request URL or path, with its query string.
            body: The request body.
            content_type: The request's content type. A type exempt from
                hashing is signed with the streaming marker.
            caller: Who the request is from. See :func:`member` and
                :func:`service`.
            signed_body: Sign these bytes instead of ``body``, to model a
                body changed after it was signed.
            request_id: The request id. The default is unique per call.
            route_id: Sign for a route other than :attr:`route_id`.
            at: When the request is signed, as seconds since the epoch. The
                default is now.
            environment: The environment the request is for: a label from
                :meth:`preview`. The default is production.
            backend_id: Sign for a backend other than :attr:`backend_id`.
            key_ids: The ids of the secret keys the request is for, to model
                one sent to a backend holding another key. An id is the
                SHA-256 of the key, in lower-case hex.
            environment_epoch: Sign for a version of the environment other
                than :attr:`environment_epoch`.
            report_url: Sign an address other than :attr:`report_url`.
            sent_as: Send the request with another request id than the one
                that is signed, so its headers are well formed but its
                signature does not verify.
        """
        if backend_id is None:
            backend_id = self.backend_id
        environment_id = ""
        if environment is not None and environment.id is not None:
            environment_id = environment.id
        parts = urlsplit(url)
        request_id = request_id or "req_" + secrets.token_hex(12)
        if route_id is None:
            route_id = self.route_id
        if at is None:
            at = time.time()
        if environment_epoch is None:
            environment_epoch = self.environment_epoch
        timestamp = int(at)
        hashed = body
        if signed_body is not None:
            hashed = signed_body
        if _wire.body_hash_exempt(content_type) or len(hashed) > _wire.MAX_BODY_BYTES:
            body_hash = _wire.STREAMING_BODY_HASH
        elif not hashed:
            body_hash = _wire.EMPTY_BODY_SHA256
        else:
            body_hash = _wire.hash_body(hashed)
        headers: dict[str, str] = {}
        context_header = ""
        if caller is not None:
            claims = {**caller.claims, "businessId": self.business_id}
            if environment is not None:
                claims["environmentId"] = environment.id
            context_header = _wire.encode_context(claims)
            headers[_names.HEADER_CONTEXT] = context_header
        signed = _signing.RequestClaims(
            method=method,
            path=parts.path or "/",
            query=parts.query,
            body_hash=body_hash,
            request_id=request_id,
            timestamp=timestamp,
            business_id=self.business_id,
            backend_id=backend_id,
            environment_id=environment_id,
            environment_epoch=environment_epoch,
            route_id=route_id,
            policy_version=_POLICY_VERSION,
            context_hash=_wire.hash_body(context_header.encode()),
            key_ids=self._recipients(key_ids),
            report_url=report_url or self.report_url,
        )
        headers.update(self._keys.sign(signed, _names.HEADER_SIGNATURE))
        headers.update(
            {
                _names.HEADER_REQUEST_ID: sent_as or request_id,
                _names.HEADER_TIMESTAMP: str(timestamp),
                _names.HEADER_BUSINESS_ID: self.business_id,
                _names.HEADER_BACKEND_ID: backend_id,
                _names.HEADER_ROUTE_ID: route_id,
                _names.HEADER_POLICY_VERSION: _POLICY_VERSION,
                _names.HEADER_BODY_HASH: body_hash,
                # Production is signed as an empty environment id, and the
                # header must still be sent.
                _names.HEADER_ENVIRONMENT_ID: environment_id,
                _names.HEADER_ENVIRONMENT_EPOCH: str(environment_epoch),
                _names.HEADER_REPORT_URL: signed.report_url,
            }
        )
        return headers

    def _recipients(self, key_ids: Sequence[str] | None) -> tuple[str, ...]:
        if key_ids is None:
            key_ids = (self.key_id,)
        return tuple(key_ids)

    def header_usage(self, headers: Mapping[str, str]) -> dict[str, dict[str, int]] | None:
        """Return the usage a response carries in its headers, as the gateway reads it.

        Keyed by meter and then by measure. ``None`` when the response
        carries none, or its signature does not match.
        """
        payload = self._header_payload(headers)
        if payload is None:
            return None
        return usage_of(payload.get("measurements", []))

    def _header_payload(self, headers: Mapping[str, str]) -> dict[str, Any] | None:
        found = {name.lower(): value for name, value in headers.items()}
        payload = found.get(_names.HEADER_METERING)
        if (
            not payload
            or found.get(_names.HEADER_METERING_TOKEN) != self.secret_key
            or found.get(_names.HEADER_METERING_SIGNATURE)
            != _wire.hmac_base64url(payload.encode(), self.secret_key)
        ):
            return None
        loaded: dict[str, Any] = json.loads(payload)
        return loaded

    def sign_webhook(
        self,
        event_type: WebhookEventType | str,
        data: Mapping[str, Any],
        *,
        delivery_id: str | None = None,
        key_ids: Sequence[str] | None = None,
        at: float | None = None,
        environment: Environment | None = None,
    ) -> SignedWebhook:
        """Build and sign a webhook delivery the way the platform does.

        Args:
            event_type: The event type, such as
                :attr:`WebhookEventType.SUBSCRIPTION_CREATED`. A string stands for
                an event type newer than this SDK, to test
                :meth:`Client.on_unknown`.
            data: The event's payload.
            delivery_id: The delivery id. The default is unique per call.
            key_ids: The ids of the secret keys that may receive the event,
                to model one meant for another backend. See :meth:`sign`.
            at: When the delivery is signed, as seconds since the epoch.
            environment: The environment the event happened in: a label from
                :meth:`preview`. The default is production.
        """
        label = environment or _PRODUCTION_LABEL
        delivery_id = delivery_id or "test_" + secrets.token_hex(12)
        now = at
        if now is None:
            now = time.time()
        created_at = datetime.fromtimestamp(now, tz=UTC).isoformat(timespec="milliseconds")
        body = json.dumps(
            {
                "id": delivery_id,
                "type": event_type,
                "createdAt": created_at.replace("+00:00", "Z"),
                "businessId": self.business_id,
                "environmentId": label.id,
                "environment": _label(label),
                "data": dict(data),
            },
            separators=(",", ":"),
        ).encode()
        headers = self._sign_delivery(
            body,
            delivery_id=delivery_id,
            event_type=str(event_type),
            business_id=self.business_id,
            environment_id=label.id or "",
            timestamp=int(now),
            key_ids=key_ids,
        )
        headers.update(
            {
                _names.LOWER_CONTENT_TYPE: _names.JSON,
                _names.HEADER_WEBHOOK_EVENT: str(event_type),
            }
        )
        return SignedWebhook(id=delivery_id, body=body, headers=headers)

    def _sign_delivery(
        self,
        body: bytes,
        *,
        delivery_id: str,
        event_type: str,
        business_id: str,
        environment_id: str,
        timestamp: int,
        key_ids: Sequence[str] | None = None,
    ) -> dict[str, str]:
        claims = _signing.WebhookClaims(
            webhook_id=delivery_id,
            timestamp=timestamp,
            business_id=business_id,
            environment_id=environment_id,
            event_type=event_type,
            body_hash=_wire.hash_body(body),
            key_ids=self._recipients(key_ids),
        )
        return {
            **self._keys.sign(claims, _names.HEADER_WEBHOOK_SIGNATURE),
            _names.HEADER_WEBHOOK_ID: delivery_id,
            _names.HEADER_WEBHOOK_TIMESTAMP: str(timestamp),
        }

    def transport(self, request: HTTPRequest) -> HTTPResponse:
        """Answer a call the SDK makes to the Farther Shore API."""
        path = urlsplit(request.url).path
        headers = {name.lower(): value for name, value in request.headers.items()}
        if headers.get(_names.LOWER_AUTHORIZATION) != _names.BEARER + self.secret_key:
            return reply(401, error(ErrorCode.INVALID_TOKEN.value, "unknown secret key"))
        if path == BOOTSTRAP_PATH:
            return self._answer_bootstrap(request.body or b"{}")
        if path in (_REPORTS_PATH, _METERING_PATH):
            return self._receive_report(headers, request.body or b"")
        if path in ("/v1/runtime/health", "/v1/runtime/drift"):
            return reply(200, {"ok": True})
        return reply(404, error("not_found", "no such endpoint"))

    def _answer_bootstrap(self, body: bytes) -> HTTPResponse:
        target = json.loads(body).get("target")
        if target is None:
            return reply(200, self._bootstrap())
        label = self._labelled(target["environment"])
        if label is None or target["backend"] not in (self.backend_id, self.backend_slug):
            return reply(404, error("target_not_found", "no such backend in that environment"))
        answer = self._bootstrap()
        answer["environment"] = {
            **answer["environment"],
            "id": label.id,
            "epoch": self.environment_epoch,
        }
        return reply(200, answer)

    def _labelled(self, name: str) -> Environment | None:
        if name == EnvironmentKind.PRODUCTION.value:
            return _PRODUCTION_LABEL
        return next((e for e in self._previews if name in (e.id, e.slug, e.name)), None)

    def _bootstrap(self) -> dict[str, Any]:
        return {
            "business": {"id": self.business_id, "slug": "test"},
            "backend": {"id": self.backend_id, "slug": self.backend_slug, "name": "Backend"},
            "backendIds": [self.backend_id],
            "environments": [_label(e) for e in (_PRODUCTION_LABEL, *self._previews)],
            "environment": {"kind": "test", **self._key_scope()},
            "metering": {
                "enabled": True,
                "endpoint": _METERING_PATH,
                "credential": self.secret_key,
                "allowedMeters": [],
                "allowedRoutes": [],
                "perEventMax": 1_000_000_000,
            },
            "routes": [
                {"id": self.route_id, "method": "POST", "path": "/", "backendId": self.backend_id}
            ],
            "policyVersion": _POLICY_VERSION,
            "lock": {"surfaceHash": "sha256:test", "lockVersion": 1},
            "refreshAfterSeconds": 3600,
        }

    def _key_scope(self) -> dict[str, Any]:
        served = self._served
        if served is None:
            accepts = {EnvironmentKind.PRODUCTION.value: True, "nonProduction": "all"}
            return {"id": None, "scope": "all", "accepts": accepts}
        production = any(e.id is None for e in served)
        previews = [e.id for e in served if e.id is not None]
        environment_id = None
        scope = "selected"
        if production and not previews:
            scope = EnvironmentKind.PRODUCTION.value
        elif len(previews) == 1 and not production:
            environment_id = previews[0]
            scope = f"env:{environment_id}"
        accepts = {EnvironmentKind.PRODUCTION.value: production, "nonProduction": previews}
        return {"id": environment_id, "scope": scope, "accepts": accepts}

    def _receive_report(self, headers: Mapping[str, str], body: bytes) -> HTTPResponse:
        with self._lock:
            if self._fail > 0:
                self._fail -= 1
                return reply(503, error("unavailable", "try again"))
        if headers.get(_names.HEADER_METERING_SIGNATURE) != _wire.hmac_base64url(
            body, self.secret_key
        ):
            return reply(
                422, error("attestation_signature_invalid", "the usage signature does not match")
            )
        try:
            event = json.loads(body)
            if is_events_report(event):
                return self._receive_events(event)
            # Late usage may name these for analytics, never as nothing.
            for named in ("subscriberId", "routeId", "compiledPlanId", "occurredAt"):
                if named in event and not (isinstance(event[named], str) and event[named]):
                    raise ValueError(named)
            report = Report(
                request_id=event["requestId"],
                subscription_id=event["subscriptionId"],
                usage=usage_of(event.get("measurements", [])),
                units_consumed=event.get("unitsConsumed"),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return reply(400, error("invalid_metering_event", "the event is malformed"))
        if not report.usage and not report.units_consumed:
            return reply(422, error("post_stream_usage_empty", "the event reports no usage"))
        with self._lock:
            self._reports.append(report)
        return reply(202, {"ok": True})

    def _receive_events(self, report: Mapping[str, Any]) -> HTTPResponse:
        if not self._events.receive(report):
            return reply(422, error("report_invalid", "the events are malformed"))
        return reply(202, {"accepted": True})


_PRODUCTION_LABEL = Environment(
    id=None,
    slug=EnvironmentKind.PRODUCTION.value,
    name=EnvironmentKind.PRODUCTION.value,
    kind=EnvironmentKind.PRODUCTION,
)


def _label(environment: Environment) -> dict[str, Any]:
    return {
        "id": environment.id,
        "slug": environment.slug,
        "name": environment.name,
        "kind": environment.kind,
        "branch": environment.branch,
    }
