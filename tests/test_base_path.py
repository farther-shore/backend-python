"""A backend whose origin has a path: the gateway signs the path without it."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import reference_apps
from conftest import CALLER, Platform
from farthershore_backend import (
    ConfigurationError,
    ErrorCode,
    FartherShoreError,
    IncomingRequest,
    Usage,
    WebhookEventType,
)
from farthershore_backend._base_path import check_base_path, without_base_path
from farthershore_backend._routes import surface_hash
from farthershore_backend.adapter import ResponseState


@pytest.mark.parametrize(
    ("base_path", "path", "expected"),
    [
        ("/api", "/api/v1/widgets", "/v1/widgets"),
        ("/api", "/api/", "/"),
        ("/api", "/api", "/"),
        ("/api", "/v1/widgets", "/v1/widgets"),
        ("/api", "/apiary/v1", "/apiary/v1"),
        ("/api", "/api/api/v1", "/api/v1"),
        ("/api", "/v1/api/x", "/v1/api/x"),
        ("/compute/v1/api", "/compute/v1/api/v1/x", "/v1/x"),
        ("", "/api/v1", "/api/v1"),
    ],
)
def test_the_public_path(base_path: str, path: str, expected: str) -> None:
    assert without_base_path(base_path, path) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/",
        "api",
        "/api/",
        "//api",
        "/a//b",
        "/api?x",
        "/api#x",
        "/api ",
        "/api\n",
        "/../api",
        "/api/.",
        "https://example.com/api",
        "/café",
        "/api\x00",
        "/api\x7f",
        1,
    ],
)
def test_what_is_not_a_path_is_refused_at_creation(platform: Platform, value: Any) -> None:
    with pytest.raises(ConfigurationError):
        platform.client(base_path=value)


def test_a_path_outside_ascii_is_written_as_in_the_url(platform: Platform) -> None:
    with pytest.raises(ConfigurationError, match="percent-encoded"):
        platform.client(base_path="/café")
    client = platform.client(base_path="/caf%C3%A9")
    assert client.public_path("/caf%C3%A9/v1/widgets") == "/v1/widgets"
    headers = platform.sign("GET", "/v1/widgets", caller=CALLER)
    client.verify_request(
        IncomingRequest(method="GET", path="/caf%C3%A9/v1/widgets", headers=headers)
    )


def test_a_segment_may_start_with_a_dot() -> None:
    assert check_base_path("/.internal/api") == "/.internal/api"


@pytest.mark.parametrize("path", ["/api/v1/widgets", "/v1/widgets"])
def test_a_request_verifies_and_reports_usage_for_the_public_path(
    platform: Platform, path: str
) -> None:
    client = platform.client(base_path="/api")
    state = ResponseState()
    headers = platform.sign("POST", "/v1/widgets", caller=CALLER)
    request = IncomingRequest(method="POST", path=path, headers=headers, response=state)
    client.verify_request(request).report(Usage(meter="widgets", values={"widgets": 1}))
    assert json.loads(state.start()["x-fs-metering"])["path"] == "/v1/widgets"


def test_verifying_without_blocking_does_the_same(platform: Platform) -> None:
    client = platform.client(base_path="/api")
    headers = platform.sign("GET", "/v1/widgets", caller=CALLER)
    request = IncomingRequest(method="GET", path="/api/v1/widgets", headers=headers)
    assert asyncio.run(client.verify_request_async(request)).business_id == platform.business_id


def test_the_prefix_is_refused_when_it_was_not_named(platform: Platform) -> None:
    headers = platform.sign("GET", "/v1/widgets", caller=CALLER)
    request = IncomingRequest(method="GET", path="/api/v1/widgets", headers=headers)
    with pytest.raises(FartherShoreError) as caught:
        platform.client().verify_request(request)
    assert caught.value.code == ErrorCode.BAD_SIGNATURE


def test_routes_are_compared_without_it(platform: Platform) -> None:
    platform.overrides["lock"] = {
        "surfaceHash": surface_hash([("POST", "/v1/widgets")]),
        "lockVersion": 1,
    }
    result = platform.client(base_path="/api").ready([("POST", "/api/v1/widgets")])
    assert result is not None
    assert result.in_sync


async def _asgi_status(app: Any, path: str, headers: dict[str, str], body: bytes) -> int:
    statuses: list[int] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
    }
    await app(scope, receive, send)
    return statuses[0]


def _wsgi_status(app: Any, path: str, headers: dict[str, str], body: bytes) -> int:
    from test_wsgi import environ, run

    platform = Platform()
    env = environ(platform, "POST", path, body=body, signed=False, extra=headers)
    exchange, _ = run(app, env)
    return exchange.code


@pytest.mark.parametrize("server", ["asgi", "wsgi", "django"])
def test_each_integration_answers_webhooks_and_requests_under_it(
    platform: Platform, server: str
) -> None:
    client = platform.client(base_path="/api")
    received: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(lambda event: received.append(event.id))
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    signed = platform.sign("POST", "/v1/widgets", caller=CALLER)

    async def asgi_ok(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def deliver(path: str, headers: dict[str, str], body: bytes) -> int:
        if server == "asgi":
            from farthershore_backend.asgi import FartherShoreMiddleware as Asgi

            return asyncio.run(_asgi_status(Asgi(asgi_ok, client), path, headers, body))
        if server == "wsgi":
            from farthershore_backend.wsgi import FartherShoreMiddleware as Wsgi
            from test_wsgi import ok

            return _wsgi_status(Wsgi(ok, client), path, headers, body)
        reference_apps._django_setup(client, lambda: None)
        from django.test import Client

        response = Client().post(
            path, data=body, content_type="application/json", headers=dict(headers)
        )
        return response.status_code

    assert deliver("/api/_fs/webhooks", dict(delivery.headers), delivery.body) == 200
    assert received == [delivery.id]
    # Django's test project serves no such route: past the check it is a 404.
    expected = {"asgi": 200, "wsgi": 200, "django": 404}[server]
    assert deliver("/api/v1/widgets", signed, b"") == expected
