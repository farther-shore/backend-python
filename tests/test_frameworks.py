"""Each framework through its own test client, the way a builder would test."""

import asyncio
import http.client
import io
import json
import subprocess
import sys
from typing import Annotated, Any
from urllib.parse import urlsplit

import pytest

import reference_apps
import servers
from conftest import CALLER
from farthershore_backend import CallerContext, ErrorCode, Usage, WebhookEventType
from farthershore_backend.testing import FakePlatform, member, service

BODY = b'{"q":1}'
JSON = {"Content-Type": "application/json"}


def signed(platform: FakePlatform, method: str, path: str, body: bytes = b"", **options: Any):
    return {**JSON, **platform.sign(method, path, body=body, caller=CALLER, **options)}


# --- Flask -----------------------------------------------------------------


def test_flask_test_client() -> None:
    platform = FakePlatform()
    app = reference_apps.flask_app(platform.client(), lambda: None)
    client = app.test_client()

    response = client.post(
        "/v1/echo?x=1", data=BODY, headers=signed(platform, "POST", "/v1/echo?x=1", BODY)
    )
    assert response.status_code == 200
    assert response.get_json() == {
        "body": {"q": 1},
        "org": "org-1",
        "platformHeaders": [],
        "query": "x=1",
    }
    assert platform.header_usage(response.headers) == {"calls": {"calls": 1}}

    assert client.post("/v1/echo", data=BODY, headers=JSON).get_json() == {
        "error": ErrorCode.MISSING_SIGNATURE
    }
    denied = client.post("/v1/admin", headers=signed(platform, "POST", "/v1/admin"))
    assert (denied.status_code, denied.get_json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
    assert denied.content_type == "application/json; charset=utf-8"
    missing = client.get("/v1/nowhere", headers=signed(platform, "GET", "/v1/nowhere"))
    assert missing.status_code == 404
    assert client.get("/v1/echo", headers=signed(platform, "GET", "/v1/echo")).status_code == 405


def test_flask_form_parsing_still_works() -> None:
    from flask import Flask, request

    from farthershore_backend.flask import FartherShore

    platform = FakePlatform()
    extension = FartherShore(client=platform.client())
    app = Flask(__name__)
    extension.init_app(app)
    assert app.extensions["farthershore"] is extension

    @app.post("/form")
    def form() -> Any:
        raw = request.get_data(as_text=True)
        return {"name": request.form["name"], "raw": raw}

    body = b"name=Ada+L&x=1"
    headers = platform.sign("POST", "/form", body=body)
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    response = app.test_client().post("/form", data=body, headers=headers)
    assert response.get_json() == {"name": "Ada L", "raw": "name=Ada+L&x=1"}


# --- FastAPI and Starlette -------------------------------------------------


def test_fastapi_fresh_import_and_request_with_warnings_as_errors() -> None:
    """An uncached import catches deprecated telemetry and test-client APIs."""
    code = """
from fastapi import FastAPI
from starlette.testclient import TestClient
from farthershore_backend.fastapi import FartherShoreMiddleware

app = FastAPI()

@app.get('/healthz')
def health():
    return {'ok': True}

with TestClient(app) as client:
    response = client.get('/healthz')
    assert response.status_code == 200, response.text
    assert response.json() == {'ok': True}
"""
    result = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_fastapi_test_client() -> None:
    from starlette.testclient import TestClient

    platform = FakePlatform()
    app = reference_apps.fastapi_app(platform.client(), lambda: None)
    with TestClient(app) as client:
        response = client.post(
            "/v1/echo?x=1", content=BODY, headers=signed(platform, "POST", "/v1/echo?x=1", BODY)
        )
        assert response.status_code == 200, response.text
        assert response.json()["org"] == "org-1"
        assert platform.header_usage(response.headers) == {"calls": {"calls": 1}}
        assert client.post("/v1/echo", content=BODY, headers=JSON).json() == {
            "error": ErrorCode.MISSING_SIGNATURE
        }
        denied = client.post("/v1/admin", headers=signed(platform, "POST", "/v1/admin"))
        assert (denied.status_code, denied.json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
        invalid = client.post(
            "/v1/echo", content=b"[1]", headers=signed(platform, "POST", "/v1/echo", b"[1]")
        )
        assert invalid.status_code == 422


def test_fastapi_dependencies() -> None:
    from fastapi import Depends, FastAPI
    from starlette.testclient import TestClient

    from farthershore_backend.fastapi import (
        Caller,
        FartherShoreMiddleware,
        Verified,
        requires,
    )

    platform = FakePlatform()
    app = FastAPI()
    app.add_middleware(FartherShoreMiddleware, client=platform.client())

    @app.get("/anyone")
    def anyone(ctx: Verified) -> dict[str, Any]:
        return {"caller": ctx.principal is not None}

    @app.get("/caller")
    def with_caller(caller: Caller) -> dict[str, Any]:
        return {"member": caller.principal.subject.member_id}

    @app.get("/writer")
    def writer(
        caller: Annotated[CallerContext, Depends(requires("widgets:write"))],
    ) -> dict[str, Any]:
        caller.report(Usage(meter="widgets", values={"widgets": 1}))
        return {"ok": True}

    open_app = FastAPI()

    @open_app.get("/caller")
    def unprotected(caller: Caller) -> dict[str, Any]:
        return {}

    @open_app.get("/anyone")
    def unprotected_too(ctx: Verified) -> dict[str, Any]:
        return {}

    with TestClient(app) as client:
        assert client.get("/anyone", headers=platform.sign("GET", "/anyone")).json() == {
            "caller": False
        }
        refused = client.get("/caller", headers=platform.sign("GET", "/caller"))
        assert (refused.status_code, refused.json()) == (
            401,
            {"error": ErrorCode.PRINCIPAL_REQUIRED},
        )
        assert client.get("/caller", headers=signed(platform, "GET", "/caller")).json() == {
            "member": "user-1"
        }
        denied = client.get("/writer", headers=signed(platform, "GET", "/writer"))
        assert denied.json() == {"error": ErrorCode.PERMISSION_DENIED}
        writer_headers = platform.sign(
            "GET", "/writer", caller=service("org-1", "sa_1", "key_1", "widgets:*")
        )
        allowed = client.get("/writer", headers=writer_headers)
        assert allowed.json() == {"ok": True}
        assert platform.header_usage(allowed.headers) == {"widgets": {"widgets": 1}}

    with TestClient(open_app, raise_server_exceptions=False) as client:
        assert client.get("/caller").status_code == 500
        assert client.get("/anyone").status_code == 500


# --- Django ----------------------------------------------------------------


@pytest.fixture
def django_platform() -> FakePlatform:
    platform = FakePlatform()
    reference_apps._django_setup(platform.client(), lambda: None)
    return platform


def django_headers(headers: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key != "Content-Type"}


def test_django_test_client(django_platform: FakePlatform) -> None:
    from django.test import Client

    platform = django_platform
    client = Client()
    response = client.post(
        "/v1/echo?x=1",
        data=BODY,
        content_type="application/json",
        headers=django_headers(signed(platform, "POST", "/v1/echo?x=1", BODY)),
    )
    assert response.status_code == 200, response.content
    assert response.json() == {
        "body": {"q": 1},
        "org": "org-1",
        "platformHeaders": [],
        "query": "x=1",
    }
    assert platform.header_usage(response.headers) == {"calls": {"calls": 1}}
    refused = client.post("/v1/echo", data=BODY, content_type="application/json")
    assert (refused.status_code, refused.json()) == (401, {"error": ErrorCode.MISSING_SIGNATURE})
    denied = client.post(
        "/v1/admin",
        data=b"",
        content_type="application/json",
        headers=django_headers(signed(platform, "POST", "/v1/admin")),
    )
    assert (denied.status_code, denied.json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
    assert denied["Content-Type"] == "application/json; charset=utf-8"


def test_django_reads_a_chunked_body_under_wsgi(django_platform: FakePlatform) -> None:
    from django.core.handlers.wsgi import WSGIRequest
    from django.test import RequestFactory

    from farthershore_backend import MAX_BODY_BYTES
    from farthershore_backend.django import FartherShoreMiddleware

    platform = django_platform
    seen: list[bytes] = []

    def view(request: Any) -> Any:
        from django.http import HttpResponse

        seen.append(request.body)
        return HttpResponse(b"ok")

    def send(sent: bytes, signed_body: bytes) -> int:
        environ = (
            RequestFactory()
            .post(
                "/v1/echo",
                content_type="application/json",
                headers=django_headers(signed(platform, "POST", "/v1/echo", signed_body)),
            )
            .environ
        )
        # What a WSGI server passes on for "Transfer-Encoding: chunked".
        environ.pop("CONTENT_LENGTH", None)
        environ["wsgi.input"] = io.BytesIO(sent)
        environ["wsgi.input_terminated"] = True
        return FartherShoreMiddleware(view)(WSGIRequest(environ)).status_code

    assert send(BODY, BODY) == 200
    assert seen == [BODY]
    assert send(BODY + b" ", BODY) == 401
    assert send(b"x" * (MAX_BODY_BYTES + 1), BODY) == 413
    assert seen == [BODY]


def test_django_reads_a_chunked_webhook_under_wsgi(django_platform: FakePlatform) -> None:
    from django.conf import settings
    from django.core.handlers.wsgi import WSGIRequest
    from django.test import RequestFactory

    from farthershore_backend.adapter import WEBHOOK_MAX_BODY_BYTES
    from farthershore_backend.django import FartherShoreMiddleware

    handled: list[str] = []
    settings.FARTHERSHORE_CLIENT.on(WebhookEventType.PAYMENT_FAILED)(
        lambda event: handled.append(event.id)
    )
    delivery = django_platform.sign_webhook(WebhookEventType.PAYMENT_FAILED, {})

    def send(body: bytes) -> int:
        environ = (
            RequestFactory()
            .post("/_fs/webhooks", content_type="application/json", headers=dict(delivery.headers))
            .environ
        )
        environ.pop("CONTENT_LENGTH", None)
        environ["wsgi.input"] = io.BytesIO(body)
        environ["wsgi.input_terminated"] = True
        return FartherShoreMiddleware(lambda request: None)(WSGIRequest(environ)).status_code

    assert send(delivery.body) == 200
    assert handled == [delivery.id]
    assert send(b"x" * (WEBHOOK_MAX_BODY_BYTES + 1)) == 413


@pytest.mark.parametrize("path", ["/caf\u00e9/a b", "/\u65e5\u672c/%"])
def test_django_encodes_a_path_the_server_only_gave_decoded(path: str) -> None:
    from django.core.handlers.asgi import ASGIRequest

    from farthershore_backend import asgi
    from farthershore_backend.django import _describe

    scope: dict[str, Any] = {"type": "http", "method": "GET", "path": path, "headers": []}
    request = ASGIRequest(scope, io.BytesIO())
    assert _describe(request)[0] == asgi._target(scope)[0]


def test_django_async_client(django_platform: FakePlatform) -> None:
    from django.test import AsyncClient

    platform = django_platform

    async def main() -> None:
        client = AsyncClient()
        response = await client.post(
            "/v1/echo?x=1",
            data=BODY,
            content_type="application/json",
            headers=django_headers(signed(platform, "POST", "/v1/echo?x=1", BODY)),
        )
        assert response.status_code == 200, response.content
        assert response.json()["platformHeaders"] == []
        assert platform.header_usage(response.headers) == {"calls": {"calls": 1}}
        refused = await client.post("/v1/echo", data=BODY, content_type="application/json")
        assert refused.json() == {"error": ErrorCode.MISSING_SIGNATURE}

    asyncio.run(main())


def test_django_webhooks_and_streaming(django_platform: FakePlatform) -> None:
    from django.conf import settings
    from django.test import Client

    platform = django_platform
    received: list[str] = []
    settings.FARTHERSHORE_CLIENT.on(WebhookEventType.SUBSCRIPTION_CREATED)(
        lambda event: received.append(event.id)
    )
    client = Client()
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    response = client.post(
        "/_fs/webhooks",
        data=delivery.body,
        content_type="application/json",
        headers={k: v for k, v in delivery.headers.items() if k != "content-type"},
    )
    assert (response.status_code, response.json()["kind"]) == (200, "handled")
    assert received == [delivery.id]
    wrong = client.get("/_fs/webhooks")
    assert (wrong.status_code, wrong.json(), wrong["Allow"]) == (
        405,
        {"error": ErrorCode.METHOD_NOT_ALLOWED},
        "POST",
    )

    stream = client.get("/v1/stream", headers=django_headers(signed(platform, "GET", "/v1/stream")))
    assert b"".join(stream.streaming_content) == b"abc"
    stream.close()
    assert settings.FARTHERSHORE_CLIENT.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 6}}]


def test_django_settles_a_stream_that_ends_without_being_closed(
    django_platform: FakePlatform,
) -> None:
    from django.conf import settings
    from django.test import RequestFactory

    from farthershore_backend.django import FartherShoreMiddleware

    platform = django_platform

    def view(request: Any) -> Any:
        from django.http import StreamingHttpResponse

        meter = request.farthershore.meter_stream()

        def parts() -> Any:
            meter.add(Usage(meter="tokens", values={"output_tokens": 3}))
            yield b"a"

        return StreamingHttpResponse(parts())

    request = RequestFactory().get("/v1/stream", headers=signed(platform, "GET", "/v1/stream"))
    response = FartherShoreMiddleware(view)(request)
    assert b"".join(response.streaming_content) == b"a"
    assert settings.FARTHERSHORE_CLIENT.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 3}}]


# --- real servers ----------------------------------------------------------


def get(url: str, target: str, headers: dict[str, str]) -> tuple[int, Any]:
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    connection.request("POST", target, body=BODY, headers=headers)
    response = connection.getresponse()
    data = json.loads(response.read())
    connection.close()
    return response.status, data


ENCODED = "/v1/echo?q=a+b%26c&x=%E2%9C%93&path=a%2Fb"


@pytest.mark.parametrize(
    ("build", "server"),
    [
        (reference_apps.asgi_app, servers.Uvicorn),
        (reference_apps.starlette_app, servers.Uvicorn),
        (reference_apps.wsgi_app, servers.Werkzeug),
        (reference_apps.wsgi_app, servers.Waitress),
        (reference_apps.wsgi_app, servers.Wsgiref),
        (reference_apps.flask_app, servers.Waitress),
    ],
    ids=lambda value: getattr(value, "__name__", str(value)),
)
def test_an_encoded_query_is_verified_as_sent(build: Any, server: Any) -> None:
    platform = FakePlatform()
    fs = platform.client()
    running = server(build(fs, lambda: None))
    try:
        status, body = get(running.url, ENCODED, signed(platform, "POST", ENCODED, BODY))
        assert status == 200, body
        assert body["query"] == "q=a+b%26c&x=%E2%9C%93&path=a%2Fb"
        assert body["platformHeaders"] == []
    finally:
        running.close()
        fs.close()


@pytest.mark.parametrize(
    ("server", "exact"),
    [
        (servers.Uvicorn, True),
        (servers.Werkzeug, True),
        (servers.Waitress, True),
        (servers.Wsgiref, False),
    ],
    ids=lambda value: getattr(value, "__name__", str(value)),
)
def test_an_encoded_path_is_verified_as_sent_where_the_server_provides_it(
    server: Any, exact: bool
) -> None:
    """wsgiref provides only the decoded path, which cannot tell %2F from a slash."""
    platform = FakePlatform()
    fs = platform.client()
    seen: list[Any] = []

    async def asgi(scope: Any, receive: Any, send: Any) -> None:
        seen.append(1)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    def wsgi(environ: Any, start_response: Any) -> Any:
        seen.append(1)
        start_response("200 OK", [])
        return [b"{}"]

    if server is servers.Uvicorn:
        from farthershore_backend.asgi import FartherShoreMiddleware

        app: Any = FartherShoreMiddleware(asgi, fs)
    else:
        from farthershore_backend.wsgi import FartherShoreMiddleware as Wsgi

        app = Wsgi(wsgi, fs)
    running = server(app)
    try:
        spaced = "/v1/files/a%20b"
        assert get(running.url, spaced, signed(platform, "POST", spaced, BODY))[0] == 200
        slashed = "/v1/files/a%2Fb%2fc"
        status, body = get(running.url, slashed, signed(platform, "POST", slashed, BODY))
        assert (status == 200) is exact, body
        if not exact:
            assert body == {"error": ErrorCode.BAD_SIGNATURE}
    finally:
        running.close()
        fs.close()


def test_a_large_body_under_the_ceiling_is_verified_and_parsed() -> None:
    platform = FakePlatform()
    fs = platform.client()
    body = json.dumps({"blob": "x" * (5 * 1024 * 1024)}).encode()
    for build, server in (
        (reference_apps.starlette_app, servers.Uvicorn),
        (reference_apps.flask_app, servers.Waitress),
    ):
        running = server(build(fs, lambda: None))
        try:
            parts = urlsplit(running.url)
            connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
            headers = {**JSON, **platform.sign("POST", "/v1/echo", body=body, caller=CALLER)}
            connection.request("POST", "/v1/echo", body=body, headers=headers)
            response = connection.getresponse()
            data = json.loads(response.read())
            connection.close()
            assert response.status == 200
            assert len(data["body"]["blob"]) == 5 * 1024 * 1024
        finally:
            running.close()
    fs.close()


def test_member_and_service_helpers() -> None:
    assert member("o", "m", "a:read").claims["permissions"] == ["a:read"]
    assert service("o", "s", "k").claims["client_id"] == "k"
