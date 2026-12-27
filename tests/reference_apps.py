"""The reference app from adapter-conformance.json, once per framework.

Each builder takes the client under test and a callback to call whenever a
route's handler runs, and returns a WSGI or ASGI app.
"""

import asyncio
import json
import time
from collections.abc import Callable
from typing import Annotated, Any

from farthershore_backend import Client, ErrorCode, Usage, require_principal

CALL = Usage(meter="calls", values={"calls": 1})
Ran = Callable[[], None]


def tokens(count: int) -> Usage:
    return Usage(meter="tokens", values={"output_tokens": count})


def platform_headers(names: Any) -> list[str]:
    return [
        name
        for name in names
        if str(name).lower().replace("_", "-").startswith(("x-fs-", "http-x-fs-"))
    ]


# --- ASGI, no framework ----------------------------------------------------


def asgi_app(fs: Client, ran: Ran) -> Any:
    from farthershore_backend.asgi import FartherShoreMiddleware, get_context

    async def respond(send: Any, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": data})

    async def read(receive: Any) -> bytes:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                return body

    async def app(scope: Any, receive: Any, send: Any) -> None:
        route = (scope["method"], scope["path"])
        if route == ("POST", "/v1/admin"):
            require_principal(get_context(scope), permission="admin:write")
            ran()
            await respond(send, 200, {"ok": True})
            return
        verified = require_principal(get_context(scope))
        ran()
        if route == ("POST", "/v1/echo"):
            try:
                body = json.loads(await read(receive))
            except ValueError:
                await respond(send, 400, {"error": ErrorCode.INVALID_JSON})
                return
            verified.report(CALL)
            await respond(
                send,
                200,
                {
                    "body": body,
                    "org": verified.principal.org_id,
                    "platformHeaders": platform_headers(n.decode() for n, _ in scope["headers"]),
                    "query": scope["query_string"].decode(),
                },
            )
        elif route == ("POST", "/v1/upload"):
            await respond(send, 200, {"bytes": len(await read(receive))})
        elif route == ("GET", "/v1/stream"):
            meter = verified.meter_stream()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            for chunk in (b"a", b"b", b"c"):
                meter.add(tokens(2))
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await meter.end_async()
            await send({"type": "http.response.body", "body": b""})
        elif route == ("GET", "/v1/stream-forever"):
            verified.meter_stream().add(tokens(5))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x", "more_body": True})
            while (await receive())["type"] != "http.disconnect":
                pass
        else:
            await respond(send, 404, {"error": "not_found"})

    return FartherShoreMiddleware(app, client=fs)


# --- Starlette -------------------------------------------------------------


def starlette_app(fs: Client, ran: Ran) -> Any:
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, StreamingResponse
    from starlette.routing import Route

    from farthershore_backend.asgi import FartherShoreMiddleware, get_context

    async def echo(request: Request) -> JSONResponse:
        verified = require_principal(get_context(request))
        ran()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": ErrorCode.INVALID_JSON}, status_code=400)
        verified.report(CALL)
        assert request.state.farthershore is verified
        return JSONResponse(
            {
                "body": body,
                "org": verified.principal.org_id,
                "platformHeaders": platform_headers(request.headers.keys()),
                "query": request.url.query,
            }
        )

    async def admin(request: Request) -> JSONResponse:
        require_principal(get_context(request), permission="admin:write")
        ran()
        return JSONResponse({"ok": True})

    async def upload(request: Request) -> JSONResponse:
        require_principal(get_context(request))
        ran()
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
        return JSONResponse({"bytes": total})

    async def stream(request: Request) -> StreamingResponse:
        verified = require_principal(get_context(request))
        ran()
        meter = verified.meter_stream()

        async def body() -> Any:
            for chunk in (b"a", b"b", b"c"):
                meter.add(tokens(2))
                yield chunk
            await meter.end_async()

        return StreamingResponse(body(), media_type="text/plain")

    async def stream_forever(request: Request) -> StreamingResponse:
        verified = require_principal(get_context(request))
        ran()
        verified.meter_stream().add(tokens(5))

        async def body() -> Any:
            yield b"x"
            await asyncio.Event().wait()

        return StreamingResponse(body(), media_type="text/plain")

    return Starlette(
        routes=[
            Route("/v1/echo", echo, methods=["POST"]),
            Route("/v1/admin", admin, methods=["POST"]),
            Route("/v1/upload", upload, methods=["POST"]),
            Route("/v1/stream", stream),
            Route("/v1/stream-forever", stream_forever),
        ],
        middleware=[Middleware(FartherShoreMiddleware, client=fs)],
    )


# --- FastAPI ---------------------------------------------------------------


def fastapi_app(fs: Client, ran: Ran) -> Any:
    from fastapi import Depends, FastAPI, Request
    from fastapi.responses import StreamingResponse

    from farthershore_backend import Context
    from farthershore_backend.fastapi import Caller, FartherShoreMiddleware, requires

    app = FastAPI()
    app.add_middleware(FartherShoreMiddleware, client=fs)

    @app.post("/v1/echo")
    def echo(request: Request, body: dict[str, Any], verified: Caller) -> dict[str, Any]:
        ran()
        verified.report(CALL)
        return {
            "body": body,
            "org": verified.principal.org_id,
            "platformHeaders": platform_headers(request.headers.keys()),
            "query": request.url.query,
        }

    @app.post("/v1/admin")
    async def admin(
        verified: Annotated[Context, Depends(requires("admin:write"))],
    ) -> dict[str, bool]:
        ran()
        return {"ok": True}

    @app.post("/v1/upload")
    async def upload(request: Request, verified: Caller) -> dict[str, int]:
        ran()
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
        return {"bytes": total}

    @app.get("/v1/stream")
    async def stream(verified: Caller) -> StreamingResponse:
        ran()
        meter = verified.meter_stream()

        async def body() -> Any:
            for chunk in (b"a", b"b", b"c"):
                meter.add(tokens(2))
                yield chunk
            await meter.end_async()

        return StreamingResponse(body(), media_type="text/plain")

    @app.get("/v1/stream-forever")
    async def stream_forever(verified: Caller) -> StreamingResponse:
        ran()
        verified.meter_stream().add(tokens(5))

        async def body() -> Any:
            yield b"x"
            await asyncio.Event().wait()

        return StreamingResponse(body(), media_type="text/plain")

    return app


# --- Litestar --------------------------------------------------------------


def litestar_app(fs: Client, ran: Ran) -> Any:
    from litestar import Litestar, Request, Response, get, post
    from litestar.response import Stream

    from farthershore_backend.litestar import (
        FartherShore,
        FartherShoreMiddleware,
        get_context,
        requires,
    )

    @post("/v1/echo", status_code=200)
    async def echo(request: Request[Any, Any, Any]) -> Response[Any]:
        verified = require_principal(get_context(request))
        ran()
        try:
            body = json.loads(await request.body())
        except ValueError:
            return Response({"error": ErrorCode.INVALID_JSON}, status_code=400)
        verified.report(CALL)
        return Response(
            {
                "body": body,
                "org": verified.principal.org_id,
                "platformHeaders": platform_headers(request.headers.keys()),
                "query": request.scope["query_string"].decode(),
            }
        )

    @post("/v1/admin", status_code=200, guards=[requires("admin:write")])
    async def admin() -> dict[str, bool]:
        ran()
        return {"ok": True}

    @post("/v1/upload", status_code=200)
    async def upload(request: Request[Any, Any, Any]) -> dict[str, int]:
        require_principal(get_context(request))
        ran()
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
        return {"bytes": total}

    @get("/v1/stream")
    async def stream(request: Request[Any, Any, Any]) -> Stream:
        verified = require_principal(get_context(request))
        ran()
        meter = verified.meter_stream()

        async def body() -> Any:
            for chunk in (b"a", b"b", b"c"):
                meter.add(tokens(2))
                yield chunk
            await meter.end_async()

        return Stream(body(), media_type="text/plain")

    @get("/v1/stream-forever")
    async def stream_forever(request: Request[Any, Any, Any]) -> Stream:
        verified = require_principal(get_context(request))
        ran()
        verified.meter_stream().add(tokens(5))

        async def body() -> Any:
            yield b"x"
            await asyncio.Event().wait()

        return Stream(body(), media_type="text/plain")

    app = Litestar(
        [echo, admin, upload, stream, stream_forever],
        plugins=[FartherShore()],
        openapi_config=None,
        request_max_body_size=None,
    )
    return FartherShoreMiddleware(app, client=fs)


# --- Quart -----------------------------------------------------------------


def quart_app(fs: Client, ran: Ran) -> Any:
    from quart import Quart, Response, jsonify, request

    from farthershore_backend.quart import FartherShore, get_context, requires

    app = Quart(__name__)
    app.config["MAX_CONTENT_LENGTH"] = None
    FartherShore(app, client=fs)

    @app.post("/v1/echo")
    async def echo() -> Any:
        verified = require_principal(get_context())
        ran()
        try:
            body = json.loads(await request.get_data())
        except ValueError:
            return jsonify(error=ErrorCode.INVALID_JSON), 400
        verified.report(CALL)
        return jsonify(
            body=body,
            org=verified.principal.org_id,
            platformHeaders=platform_headers(request.headers.keys()),
            query=request.query_string.decode(),
        )

    @app.post("/v1/admin")
    @requires("admin:write")
    async def admin() -> Any:
        ran()
        return jsonify(ok=True)

    @app.post("/v1/upload")
    async def upload() -> Any:
        require_principal(get_context())
        ran()
        total = 0
        async for chunk in request.body:
            total += len(chunk)
        return jsonify(bytes=total)

    @app.get("/v1/stream")
    async def stream() -> Any:
        verified = require_principal(get_context())
        ran()
        meter = verified.meter_stream()

        async def body() -> Any:
            for chunk in (b"a", b"b", b"c"):
                meter.add(tokens(2))
                yield chunk
            await meter.end_async()

        return Response(body(), mimetype="text/plain")

    @app.get("/v1/stream-forever")
    async def stream_forever() -> Any:
        verified = require_principal(get_context())
        ran()
        verified.meter_stream().add(tokens(5))

        async def body() -> Any:
            yield b"x"
            await asyncio.Event().wait()

        response = Response(body(), mimetype="text/plain")
        response.timeout = None
        return response

    return app


# --- WSGI, no framework ----------------------------------------------------


def keep_alive() -> Any:
    """A WSGI server notices a closed connection only when a write fails."""
    while True:
        time.sleep(0.02)
        yield b" "


def wsgi_app(fs: Client, ran: Ran) -> Any:
    from farthershore_backend.wsgi import FartherShoreMiddleware, get_context

    def respond(start_response: Any, status: str, body: Any) -> list[bytes]:
        data = json.dumps(body).encode()
        start_response(
            status, [("Content-Type", "application/json"), ("Content-Length", str(len(data)))]
        )
        return [data]

    def read(environ: Any) -> bytes:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        if not length:
            return b""
        return environ["wsgi.input"].read(length)

    def app(environ: Any, start_response: Any) -> Any:
        route = (environ["REQUEST_METHOD"], environ["PATH_INFO"])
        if route == ("POST", "/v1/admin"):
            require_principal(get_context(environ), permission="admin:write")
            ran()
            return respond(start_response, "200 OK", {"ok": True})
        verified = require_principal(get_context(environ))
        ran()
        if route == ("POST", "/v1/echo"):
            try:
                body = json.loads(read(environ))
            except ValueError:
                return respond(start_response, "400 Bad Request", {"error": ErrorCode.INVALID_JSON})
            verified.report(CALL)
            return respond(
                start_response,
                "200 OK",
                {
                    "body": body,
                    "org": verified.principal.org_id,
                    "platformHeaders": platform_headers(environ),
                    "query": environ["QUERY_STRING"],
                },
            )
        if route == ("POST", "/v1/upload"):
            return respond(start_response, "200 OK", {"bytes": len(read(environ))})
        if route == ("GET", "/v1/stream"):
            meter = verified.meter_stream()

            def body() -> Any:
                for chunk in (b"a", b"b", b"c"):
                    meter.add(tokens(2))
                    yield chunk
                meter.end()

            start_response("200 OK", [("Content-Type", "text/plain")])
            return body()
        if route == ("GET", "/v1/stream-forever"):
            verified.meter_stream().add(tokens(5))

            def forever() -> Any:
                yield b"x"
                yield from keep_alive()

            start_response("200 OK", [("Content-Type", "text/plain")])
            return forever()
        return respond(start_response, "404 Not Found", {"error": "not_found"})

    return FartherShoreMiddleware(app, client=fs)


# --- Flask -----------------------------------------------------------------


def flask_app(fs: Client, ran: Ran) -> Any:
    from flask import Flask, Response, jsonify, request

    from farthershore_backend.flask import FartherShore, get_context

    def caller(permission: str | None = None) -> Any:
        return require_principal(get_context(), permission=permission)

    app = Flask(__name__)
    FartherShore(app, client=fs)

    @app.post("/v1/echo")
    def echo() -> Any:
        verified = caller()
        ran()
        body = request.get_json()
        verified.report(CALL)
        assert get_context() is verified
        return jsonify(
            body=body,
            org=verified.principal.org_id,
            platformHeaders=platform_headers(request.headers.keys()),
            query=request.query_string.decode(),
        )

    @app.post("/v1/admin")
    def admin() -> Any:
        caller(permission="admin:write")
        ran()
        return jsonify(ok=True)

    @app.post("/v1/upload")
    def upload() -> Any:
        caller()
        ran()
        return jsonify(bytes=len(request.stream.read()))

    @app.get("/v1/stream")
    def stream() -> Any:
        verified = caller()
        ran()
        meter = verified.meter_stream()

        def body() -> Any:
            for chunk in (b"a", b"b", b"c"):
                meter.add(tokens(2))
                yield chunk
            meter.end()

        return Response(body(), mimetype="text/plain")

    @app.get("/v1/stream-forever")
    def stream_forever() -> Any:
        verified = caller()
        ran()
        verified.meter_stream().add(tokens(5))

        def body() -> Any:
            yield b"x"
            yield from keep_alive()

        return Response(body(), mimetype="text/plain")

    return app


# --- Django ----------------------------------------------------------------

django_ran: Ran = lambda: None  # noqa: E731


def _django_setup(fs: Client, ran: Ran) -> None:
    import django
    from django.conf import settings

    global django_ran
    django_ran = ran
    if not settings.configured:
        settings.configure(
            DEBUG=False,
            SECRET_KEY="django-tests",
            ALLOWED_HOSTS=["*"],
            ROOT_URLCONF="django_urls",
            MIDDLEWARE=[
                # Something ahead of the SDK may already have looked at the headers.
                "django_urls.ReadsHeadersFirst",
                "farthershore_backend.django.FartherShoreMiddleware",
            ],
            FARTHERSHORE_CLIENT=fs,
            LOGGING_CONFIG=None,
        )
        django.setup()
    settings.FARTHERSHORE_CLIENT = fs


def django_wsgi_app(fs: Client, ran: Ran) -> Any:
    _django_setup(fs, ran)
    from django.core.wsgi import get_wsgi_application

    return get_wsgi_application()


def django_asgi_app(fs: Client, ran: Ran) -> Any:
    _django_setup(fs, ran)
    from django.core.asgi import get_asgi_application

    return get_asgi_application()
