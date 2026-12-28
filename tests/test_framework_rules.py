"""What each framework expects of an integration, one rule per test."""

from __future__ import annotations

import asyncio
import inspect
import io
import threading
from typing import Any

import pytest

import reference_apps
from conftest import CALLER, Clock, Platform
from farthershore_backend import ConfigurationError, ErrorCode, FartherShoreError, Usage
from farthershore_backend import asgi as fs_asgi
from farthershore_backend import wsgi as fs_wsgi
from farthershore_backend.testing import FakePlatform, member
from test_asgi import Exchange, run, scope
from test_usage import verified
from test_wsgi import Exchange as Captured
from test_wsgi import environ

CALL = Usage(meter="calls", values={"calls": 1})
ADMIN = member("org-1", "user-1", "admin:write")
RULES_URLS = "django_rules_urls"


# --- A handler's refusal reaches the caller --------------------------------


def _starlette_app(platform: FakePlatform, *, handler: bool) -> Any:
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from farthershore_backend import require_principal

    async def admin(request: Any) -> JSONResponse:
        require_principal(fs_asgi.get_context(request), permission="admin:write")
        return JSONResponse({"ok": True})

    async def broken(request: Any) -> JSONResponse:
        raise ConfigurationError("not an answer to the caller")

    inner = Starlette(routes=[Route("/admin", admin), Route("/broken", broken)])
    if handler:
        inner.add_exception_handler(FartherShoreError, fs_asgi.refuse)
    return fs_asgi.FartherShoreMiddleware(inner, client=platform.client())


def test_a_starlette_app_wrapped_from_outside_answers_a_refusal_with_the_handler() -> None:
    from starlette.testclient import TestClient

    platform = FakePlatform()
    with TestClient(
        _starlette_app(platform, handler=True), raise_server_exceptions=False
    ) as client:
        anonymous = client.get("/admin", headers=platform.sign("GET", "/admin"))
        assert (anonymous.status_code, anonymous.json()) == (
            401,
            {"error": ErrorCode.PRINCIPAL_REQUIRED},
        )
        denied = client.get("/admin", headers=platform.sign("GET", "/admin", caller=CALLER))
        assert (denied.status_code, denied.json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
        assert denied.headers["content-type"] == "application/json; charset=utf-8"
        allowed = client.get("/admin", headers=platform.sign("GET", "/admin", caller=ADMIN))
        assert allowed.status_code == 200
        # An SDK error that is not an answer to the request stays a 500.
        broken = client.get("/broken", headers=platform.sign("GET", "/broken"))
        assert broken.status_code == 500
        assert ErrorCode.INVALID_CONFIGURATION not in broken.text


def test_without_the_handler_starlette_answers_a_refusal_itself() -> None:
    # Why the handler exists: Starlette's own error middleware is inside the wrapper.
    from starlette.testclient import TestClient

    platform = FakePlatform()
    with TestClient(
        _starlette_app(platform, handler=False), raise_server_exceptions=False
    ) as client:
        assert client.get("/admin", headers=platform.sign("GET", "/admin")).status_code == 500


def test_refuse_raises_what_is_not_a_refusal() -> None:
    error = RuntimeError("not ours")
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(fs_asgi.refuse(None, error))
    assert raised.value is error


# --- Usage is dropped when the framework answers a failure with its own 500 ---
# --- and the events the handler tracked before it failed are still sent -----


def failed_import_was_tracked_once(platform: FakePlatform, fs: Any) -> bool:
    """Whether the one event a failed handler tracked reached the platform, on its own."""
    assert fs.flush(5)
    (event,) = platform.tracked
    assert (event.name, event.properties) == ("import.failed", {"reason": "timeout"})
    assert event.subscriber_id == "org-1"
    assert event.request_id
    return True


def test_flask_drops_usage_reported_before_an_unhandled_exception() -> None:
    from flask import Flask

    from farthershore_backend.flask import FartherShore, get_context

    platform = FakePlatform()
    fs = platform.client()
    app = Flask(__name__)
    FartherShore(app, client=fs)

    @app.get("/boom")
    def boom() -> Any:
        context = get_context()
        assert context is not None
        context.track("import.failed", {"reason": "timeout"})
        context.report(CALL)
        raise RuntimeError("the view failed")

    @app.get("/fine")
    def fine() -> Any:
        context = get_context()
        assert context is not None
        context.report(CALL)
        return {"ok": True}

    client = app.test_client()
    failed = client.get("/boom", headers=platform.sign("GET", "/boom", caller=CALLER))
    assert failed.status_code == 500
    assert platform.header_usage(failed.headers) is None
    assert failed_import_was_tracked_once(platform, fs)
    served = client.get("/fine", headers=platform.sign("GET", "/fine", caller=CALLER))
    assert platform.header_usage(served.headers) == {"calls": {"calls": 1}}
    assert platform.reports == []


@pytest.fixture
def rules_platform() -> Any:
    from django.test import override_settings

    platform = FakePlatform()
    reference_apps._django_setup(platform.client(), lambda: None)
    with override_settings(ROOT_URLCONF=RULES_URLS, REST_FRAMEWORK={"UNAUTHENTICATED_USER": None}):
        yield platform


def test_django_drops_usage_reported_before_an_unhandled_exception(rules_platform: Any) -> None:
    from django.conf import settings
    from django.test import Client

    platform = rules_platform
    client = Client(raise_request_exception=False)
    failed = client.get("/boom", headers=platform.sign("GET", "/boom", caller=CALLER))
    assert failed.status_code == 500
    assert platform.header_usage(failed.headers) is None
    assert platform.reports == []
    assert failed_import_was_tracked_once(platform, settings.FARTHERSHORE_CLIENT)


def test_django_refuses_a_body_a_middleware_read_first(rules_platform: Any) -> None:
    from django.test import Client, override_settings

    platform = rules_platform
    middleware = [
        "django_rules_urls.ReadsBodyFirst",
        "farthershore_backend.django.FartherShoreMiddleware",
    ]
    body = b'{"q":1}'
    with override_settings(MIDDLEWARE=middleware):
        refused = Client(raise_request_exception=False).post(
            "/echo",
            data=body,
            content_type="application/json",
            headers=platform.sign("POST", "/echo", body=body, caller=CALLER),
        )
    assert refused.status_code == 400
    assert refused.json() == {"error": ErrorCode.RAW_BODY_UNAVAILABLE}


def test_django_drops_usage_reported_before_an_unhandled_exception_under_asgi(
    rules_platform: Any,
) -> None:
    from django.conf import settings
    from django.test import AsyncClient

    platform = rules_platform

    async def call() -> Any:
        client = AsyncClient(raise_request_exception=False)
        return await client.get(
            "/boom-async", headers=platform.sign("GET", "/boom-async", caller=CALLER)
        )

    failed = asyncio.run(call())
    assert failed.status_code == 500
    assert platform.header_usage(failed.headers) is None
    assert failed_import_was_tracked_once(platform, settings.FARTHERSHORE_CLIENT)


def test_litestar_drops_usage_reported_before_an_unhandled_exception() -> None:
    from litestar import Litestar, Request, get
    from litestar.testing import TestClient

    from farthershore_backend.litestar import FartherShore, FartherShoreMiddleware, get_context

    platform = FakePlatform()
    fs = platform.client()

    @get("/boom")
    async def boom(request: Request[Any, Any, Any]) -> dict[str, bool]:
        context = get_context(request)
        assert context is not None
        await context.track_async("import.failed", {"reason": "timeout"})
        context.report(CALL)
        raise RuntimeError("the route failed")

    @get("/broken")
    async def broken() -> dict[str, bool]:
        raise ConfigurationError("not an answer to the caller")

    app = FartherShoreMiddleware(
        Litestar([boom, broken], plugins=[FartherShore()], openapi_config=None),
        client=fs,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        failed = client.get("/boom", headers=platform.sign("GET", "/boom", caller=CALLER))
        assert failed.status_code == 500
        assert platform.header_usage(failed.headers) is None
        assert failed_import_was_tracked_once(platform, fs)
        broken_response = client.get("/broken", headers=platform.sign("GET", "/broken"))
        assert broken_response.status_code == 500
        assert ErrorCode.INVALID_CONFIGURATION not in broken_response.text


def test_quart_drops_usage_reported_before_an_unhandled_exception() -> None:
    from quart import Quart

    from farthershore_backend.quart import FartherShore, get_context

    platform = FakePlatform()
    fs = platform.client()
    app = Quart(__name__)
    extension = FartherShore(client=fs)
    extension.init_app(app)
    assert app.extensions["farthershore"] is extension

    @app.get("/boom")
    async def boom() -> Any:
        context = get_context()
        assert context is not None
        await context.track_async("import.failed", {"reason": "timeout"})
        context.report(CALL)
        raise RuntimeError("the view failed")

    async def call() -> Any:
        return await app.test_client().get(
            "/boom", headers=platform.sign("GET", "/boom", caller=CALLER)
        )

    failed = asyncio.run(call())
    assert failed.status_code == 500
    assert platform.header_usage(failed.headers) is None
    assert failed_import_was_tracked_once(platform, fs)


# --- Usage can be delivered before a handler returns -----------------------


def test_flush_waits_for_deliveries_and_leaves_the_client_open(
    platform: Platform, clock: Clock
) -> None:
    release = threading.Event()
    inner = platform.transport

    def transport(request: Any) -> Any:
        if request.url.endswith("/_fs/usage/reports"):
            release.wait(5)
        return inner(request)

    client = platform.client(_now=clock, http_client=transport)
    assert client.flush() is True

    def stream_once() -> None:
        context, state = verified(platform, client, clock)
        context.meter_stream().add(Usage(meter="tokens", values={"output_tokens": 5}))
        assert state is not None
        state.start()
        context.finish()

    stream_once()
    assert client.flush(timeout=0.05) is False
    assert platform.reports == []
    release.set()
    assert client.flush() is True
    assert len(platform.reports) == 1

    # Not a close: the next request is verified and delivered as before.
    stream_once()
    assert asyncio.run(client.flush_async()) is True
    assert len(platform.reports) == 2
    assert client.close() is True


def test_flush_takes_the_arguments_close_takes() -> None:
    from farthershore_backend import Client

    assert inspect.signature(Client.flush) == inspect.signature(Client.close)
    assert inspect.signature(Client.flush_async) == inspect.signature(Client.close_async)


# --- Django REST Framework -------------------------------------------------


def test_django_rest_framework_classes(rules_platform: Any) -> None:
    from django.test import Client

    platform = rules_platform
    client = Client()

    def get(path: str, **sign: Any) -> Any:
        return client.get(path, headers=platform.sign("GET", path, **sign))

    served = get("/drf/widgets", caller=CALLER)
    assert (served.status_code, served.json()) == (
        200,
        {"org": "org-1", "user": "user-1", "authenticated": True},
    )
    denied = get("/drf/admin", caller=CALLER)
    assert (denied.status_code, denied.json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
    anonymous = get("/drf/any")
    assert (anonymous.status_code, anonymous.json()) == (
        401,
        {"error": ErrorCode.PRINCIPAL_REQUIRED},
    )
    assert get("/drf/any", caller=CALLER).status_code == 200
    assert get("/drf/open").json() == {"auth": True}
    unsigned = client.get("/drf/widgets")
    assert (unsigned.status_code, unsigned.json()) == (401, {"error": ErrorCode.MISSING_SIGNATURE})


def test_django_rest_framework_challenge_makes_its_own_refusal_a_401() -> None:
    from farthershore_backend.drf import FartherShoreAuthentication

    assert FartherShoreAuthentication().authenticate_header(None) == "FartherShore"


# --- FastAPI dependencies run on the event loop ----------------------------


def test_fastapi_dependencies_are_coroutines() -> None:
    from typing import get_args

    from farthershore_backend import fastapi as fs_fastapi

    assert inspect.iscoroutinefunction(fs_fastapi.requires("admin:write"))
    for alias in (fs_fastapi.Caller, fs_fastapi.Verified):
        depends = get_args(alias)[1]
        assert inspect.iscoroutinefunction(depends.dependency)


# --- A refused WebSocket handshake -----------------------------------------


def test_a_refused_websocket_handshake_is_answered_over_http_where_the_server_can(
    platform: Platform,
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("the app must not run")

    middleware = fs_asgi.FartherShoreMiddleware(app, platform.client())
    unsigned = {
        **scope(platform, "GET", "/v1/socket", signed=False),
        "type": "websocket",
        "extensions": {"websocket.http.response": {}},
    }
    exchange = run(middleware, unsigned, Exchange())
    start, body = exchange.sent
    assert (start["type"], start["status"]) == ("websocket.http.response.start", 401)
    assert (b"content-type", b"application/json; charset=utf-8") in start["headers"]
    assert body["type"] == "websocket.http.response.body"
    assert exchange.json == {"error": ErrorCode.MISSING_SIGNATURE}

    plain = {**unsigned, "extensions": {}}
    assert run(middleware, plain, Exchange()).sent == [{"type": "websocket.close", "code": 1008}]


# --- Django finds its client -----------------------------------------------

_made: list[FakePlatform] = []


def make_client() -> Any:
    return _made[-1].client()


def not_a_client() -> str:
    return "nope"


def _django_middleware() -> Any:
    from farthershore_backend.django import FartherShoreMiddleware

    return FartherShoreMiddleware(lambda request: None)


def test_django_takes_a_client_a_function_or_the_dotted_path_of_either() -> None:
    from django.test import override_settings

    from farthershore_backend import Client

    platform = FakePlatform()
    reference_apps._django_setup(platform.client(), lambda: None)
    _made.append(platform)
    direct = platform.client()
    with override_settings(FARTHERSHORE_CLIENT=direct):
        assert _django_middleware().client is direct
    with override_settings(FARTHERSHORE_CLIENT=make_client):
        assert isinstance(_django_middleware().client, Client)
    with override_settings(FARTHERSHORE_CLIENT=f"{__name__}.make_client"):
        assert isinstance(_django_middleware().client, Client)
    for wrong in (None, 3, not_a_client, f"{__name__}.not_a_client"):
        with (
            override_settings(FARTHERSHORE_CLIENT=wrong),
            pytest.raises(ConfigurationError, match="FARTHERSHORE_CLIENT"),
        ):
            _django_middleware()


# --- WSGI bodies keep what the server looks for ----------------------------


class FileWrapper:
    def __init__(self, file: Any, block_size: int = 8192) -> None:
        self.file = file

    def __iter__(self) -> Any:
        return iter(lambda: self.file.read(2), b"")


def test_wsgi_hands_the_servers_own_file_wrapper_back_untouched(platform: Platform) -> None:
    made: list[Any] = []

    def app(env: Any, start_response: Any) -> Any:
        fs_wsgi.get_context(env).report(CALL)
        start_response("200 OK", [("Content-Type", "text/plain")])
        made.append(env["wsgi.file_wrapper"](io.BytesIO(b"file")))
        return made[0]

    captured = Captured()
    env = environ(platform, "GET", "/v1/file", caller=CALLER)
    env["wsgi.file_wrapper"] = FileWrapper
    result = fs_wsgi.FartherShoreMiddleware(app, platform.client())(env, captured.start_response)
    assert result is made[0]
    assert platform.header_usage(captured.header_map()) == {"calls": {"calls": 1}}
    assert b"".join(result) == b"file"


def test_wsgi_keeps_the_length_of_a_sized_body(platform: Platform) -> None:
    def app(env: Any, start_response: Any) -> Any:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"one"]

    def streamed(env: Any, start_response: Any) -> Any:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return iter([b"one"])

    client = platform.client()
    env = environ(platform, "GET", "/v1/sized")
    sized = fs_wsgi.FartherShoreMiddleware(app, client)(env, Captured().start_response)
    assert len(sized) == 1  # type: ignore[arg-type]
    assert b"".join(sized) == b"one"
    env = environ(platform, "GET", "/v1/sized")
    unsized = fs_wsgi.FartherShoreMiddleware(streamed, client)(env, Captured().start_response)
    assert not hasattr(unsized, "__len__")
    assert b"".join(unsized) == b"one"


# --- Permission helpers ----------------------------------------------------


def test_flask_requires() -> None:
    from flask import Flask

    from farthershore_backend.flask import FartherShore, requires

    platform = FakePlatform()
    app = Flask(__name__)
    FartherShore(app, client=platform.client())

    @app.get("/guarded")
    @requires("admin:write")
    def guarded() -> Any:
        return {"ok": True}

    assert guarded.__name__ == "guarded"
    client = app.test_client()

    def get(**sign: Any) -> Any:
        return client.get("/guarded", headers=platform.sign("GET", "/guarded", **sign))

    assert (get().status_code, get().get_json()) == (401, {"error": ErrorCode.PRINCIPAL_REQUIRED})
    denied = get(caller=CALLER)
    assert (denied.status_code, denied.get_json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
    assert get(caller=ADMIN).get_json() == {"ok": True}


def test_django_requires(rules_platform: Any) -> None:
    from django.test import Client

    platform = rules_platform
    client = Client()

    def get(path: str, **sign: Any) -> Any:
        return client.get(path, headers=platform.sign("GET", path, **sign))

    anonymous = get("/guarded")
    assert (anonymous.status_code, anonymous.json()) == (
        401,
        {"error": ErrorCode.PRINCIPAL_REQUIRED},
    )
    denied = get("/guarded", caller=CALLER)
    assert (denied.status_code, denied.json()) == (403, {"error": ErrorCode.PERMISSION_DENIED})
    assert get("/guarded", caller=ADMIN).json() == {"ok": True}
    assert get("/guarded-async", caller=CALLER).json() == {"ok": True}
    assert get("/guarded-async", caller=ADMIN).status_code == 403
