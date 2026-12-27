"""ASGI middleware: Starlette, FastAPI and any other ASGI app.

Add it once, around every route the gateway calls. In Starlette and FastAPI,
add it last so that it is outermost::

    from farthershore_backend import Client
    from farthershore_backend.asgi import FartherShoreMiddleware, get_context

    fs = Client()
    app.add_middleware(FartherShoreMiddleware, client=fs)

An app without a middleware list of its own is wrapped instead::

    app = FartherShoreMiddleware(app, client=fs)

A framework that answers exceptions itself, inside the app, never lets a
wrapper see them. Wrapped that way it needs two hooks: :func:`refuse` as its
handler for :class:`~farthershore_backend.FartherShoreError`, and
:func:`abandon` where it reports an unhandled exception. The Litestar and
Quart integrations do both.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from dataclasses import replace
from typing import Any

from . import (
    MAX_BODY_BYTES,
    Client,
    Context,
    FartherShoreError,
    IncomingRequest,
    adapter,
    body_hash_exempt,
)

__all__ = ["FartherShoreMiddleware", "abandon", "get_context", "refuse", "routes"]

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


_PLATFORM_PREFIX = adapter.PLATFORM_HEADER_PREFIX.encode()
_GET = "GET"
_POST = "POST"
_HEAD = "HEAD"
# ASGI scope and message names.
_HTTP = "http"
_WEBSOCKET = "websocket"
_TYPE = "type"
_STATE = "state"
_RESPONSE_KEY = adapter.CONTEXT_KEY + ".response"
_REQUEST = "http.request"
_DISCONNECT = "http.disconnect"
_RESPONSE_START = "http.response.start"
_RESPONSE_BODY = "http.response.body"
_WEBSOCKET_CLOSE = "websocket.close"
# The ASGI extension that lets a handshake be refused with an HTTP response.
_EXTENSIONS = "extensions"
_WEBSOCKET_DENIAL = "websocket.http.response"
_DENIAL_START = "websocket.http.response.start"
_DENIAL_BODY = "websocket.http.response.body"
# The close code for a refused WebSocket handshake: policy violation.
_POLICY_VIOLATION = 1008
# FastAPI's public function that lists the routes of included routers.
_FASTAPI_ROUTING = "fastapi.routing"
_ITER_ROUTE_CONTEXTS = "iter_route_contexts"
_STARLETTE_ROUTE = "starlette_route"


class _ClientGone(Exception):
    pass


class _NothingLeft(_ClientGone):
    """The connection ended before any of the body arrived."""


def get_context(scope: Any) -> Context | None:
    """Return the verified request the middleware attached, or ``None``.

    Takes an ASGI scope, or any object with a ``scope`` attribute such as a
    Starlette or FastAPI ``Request``. Pass the result to
    :func:`farthershore_backend.require_principal` to refuse a request with
    no caller.
    """
    scope = getattr(scope, "scope", scope)
    if not isinstance(scope, MutableMapping):
        return None
    state = scope.get(_STATE)
    if not isinstance(state, MutableMapping):
        return None
    context = state.get(adapter.CONTEXT_KEY)
    if isinstance(context, Context):
        return context
    return None


def abandon(scope: Any) -> None:
    """Drop the usage a request reported, when its handler failed unanswered.

    A framework that turns an unhandled exception into a 500 inside the app
    never lets the middleware see it. Call this from the framework's hook for
    such an exception, so that the caller is not billed for a response the
    handler never produced. Takes what :func:`get_context` takes.
    """
    context = get_context(scope)
    if context is None:
        return
    state = getattr(scope, "scope", scope).get(_RESPONSE_KEY)
    if isinstance(state, adapter.ResponseState):
        adapter.abandon(state, context)


async def refuse(request: Any, error: Exception) -> ASGIApp:  # noqa: ARG001
    """Answer a :class:`~farthershore_backend.FartherShoreError` raised in a handler.

    Register it as the exception handler for that error in a Starlette or
    FastAPI app that is wrapped from outside rather than given the middleware
    with ``add_middleware``::

        app.add_exception_handler(FartherShoreError, refuse)

    The answer is the error's status and ``{"error": "<code>"}``. An error
    that is not an answer to the request is raised again.
    """
    if not isinstance(error, FartherShoreError) or not adapter.answers(error):
        raise error
    status, body = adapter.refusal(error)

    async def respond(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        await _respond(send, status, body, {})

    return respond


def _flattened(items: Iterable[Any]) -> Iterable[Any]:
    """Replace each included router by its routes.

    FastAPI keeps an included router as one entry, without a path. An app that
    uses FastAPI has loaded it, so it is looked up rather than imported: this
    module also serves apps without it. Older versions, which lack the
    function, copy the routes into the app.
    """
    expand = getattr(sys.modules.get(_FASTAPI_ROUTING), _ITER_ROUTE_CONTEXTS, None)
    if expand is None:
        return items
    expanded: Iterable[Any] = expand(items)
    return expanded


def routes(app: Any) -> list[tuple[str, str]]:
    """List the routes a Starlette or FastAPI app serves, for :meth:`Client.ready`.

    Routes of included routers and mounted apps are listed too. Routes left out
    of the API schema, such as FastAPI's documentation pages, are not.
    """
    found: list[tuple[str, str]] = []

    def walk(items: Any, prefix: str) -> None:
        for entry in _flattened(items or ()):
            # Some FastAPI versions wrap a plain route or mount of an included router.
            route = getattr(entry, _STARLETTE_ROUTE, None) or entry
            path = getattr(route, "path", None)
            if not isinstance(path, str):
                continue
            methods = getattr(route, "methods", None)
            if methods:
                if not getattr(route, "include_in_schema", True):
                    continue
                names = set(methods)
                if _GET in names:
                    names.discard(_HEAD)
                found.extend((name, adapter.route_path(prefix + path)) for name in sorted(names))
            else:
                walk(getattr(route, "routes", None), prefix + path)

    walk(getattr(app, "routes", None), "")
    return found


def _text(value: bytes) -> str:
    return value.decode("utf-8", "surrogateescape")


def _target(scope: Scope) -> tuple[str, str]:
    raw_path = scope.get("raw_path")
    if raw_path:
        path = _text(raw_path)
    else:
        path = adapter.quote_path(scope.get("path", "/"))
    # Some servers leave the query on raw_path.
    return path.split("?", 1)[0], _text(scope.get("query_string") or b"")


def _headers(scope: Scope) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in scope.get("headers") or ():
        key = name.lower().decode("latin-1")
        if key not in headers:
            headers[key] = _text(value)
    return headers


async def _read_body(receive: Receive, limit: int) -> bytes | None:
    """Read the whole request body, or return ``None`` once it passes ``limit``."""
    chunks: list[bytes] = []
    total = 0
    started = False
    while True:
        message = await receive()
        if message[_TYPE] == _DISCONNECT:
            if not started:
                raise _NothingLeft
            raise _ClientGone
        started = True
        chunk = message.get("body") or b""
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


async def _signed_body(headers: dict[str, str], receive: Receive) -> tuple[bytes | None, bool]:
    """Read the body the signature covers. Returns the body, and whether it is exempt.

    Call it only for a request whose signature is proven: any other request
    is refused before any of its body is read.
    """
    if body_hash_exempt(headers.get(adapter.CONTENT_TYPE_HEADER)):
        return None, True
    declared = adapter.declared_length(headers.get(adapter.CONTENT_LENGTH_HEADER))
    if declared is not None and declared > MAX_BODY_BYTES:
        raise adapter.too_large()
    try:
        body = await _read_body(receive, MAX_BODY_BYTES)
    except _NothingLeft:
        # Either the caller has gone, or something wrapped around the SDK
        # read the body. The refusal reaches the caller only in the second
        # case.
        raise adapter.read_first() from None
    if body is None:
        raise adapter.too_large()
    return body, False


async def _respond(
    send: Send,
    status: int,
    body: bytes,
    headers: dict[str, str],
    *,
    start: str = _RESPONSE_START,
    content: str = _RESPONSE_BODY,
) -> None:
    await send(
        {
            _TYPE: start,
            "status": status,
            "headers": [
                (adapter.CONTENT_TYPE_HEADER.encode(), adapter.JSON_CONTENT_TYPE.encode()),
                (adapter.CONTENT_LENGTH_HEADER.encode(), str(len(body)).encode()),
                *((name.lower().encode(), value.encode()) for name, value in headers.items()),
            ],
        }
    )
    await send({_TYPE: content, "body": body})


class FartherShoreMiddleware:
    """Verify every request before it reaches the app.

    A request that fails is answered with the error's status and the JSON
    body ``{"error": "<code>"}``; the app is not called.

    For a request that passes, the middleware attaches the verified
    :class:`~farthershore_backend.Context` (read it with :func:`get_context`,
    or as ``request.state.farthershore`` in Starlette and FastAPI), removes
    the inbound ``x-fs-*`` headers so the context is the only source of
    identity, and leaves the body readable as usual. A body whose content
    type is exempt from hashing is not read at all.

    A :class:`~farthershore_backend.FartherShoreError` raised by the app
    before the response starts is answered the same way, so raising the error
    from :func:`~farthershore_backend.require_principal` in a handler or a
    dependency responds correctly.

    Mount it outermost, around every route the gateway calls. It also
    answers platform webhooks on ``POST /_fs/webhooks``.

    Args:
        app: The ASGI app to protect.
        client: The client to verify with.
    """

    def __init__(self, app: ASGIApp, client: Client) -> None:
        self.app = app
        self.client = client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one connection as an ASGI application."""
        if scope[_TYPE] not in (_HTTP, _WEBSOCKET) or get_context(scope) is not None:
            await self.app(scope, receive, send)
            return
        try:
            if scope[_TYPE] == _WEBSOCKET:
                await self._websocket(scope, receive, send)
            else:
                await self._http(scope, receive, send)
        except _ClientGone:
            return

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        path, query = _target(scope)
        headers = _headers(scope)
        if self.client.public_path(path) == adapter.WEBHOOK_PATH:
            await self._webhook(scope, receive, send, headers)
            return

        state = adapter.ResponseState()
        unread = IncomingRequest(
            method=scope["method"], path=path, raw_query=query, headers=headers, response=state
        )
        try:
            proof = await self.client.check_signature_async(unread)
            body, exempt = await _signed_body(headers, receive)
            context = await self.client.verify_request_async(
                replace(unread, body=body, body_exempt=exempt, proof=proof)
            )
        except FartherShoreError as error:
            # Logged first: sending fails when the caller has gone away.
            adapter.log_refused(self.client, error)
            await _respond(send, *adapter.refusal(error), {})
            return

        replayed = body is None

        async def receive_again() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {_TYPE: _REQUEST, "body": body, "more_body": False}
            return await receive()

        async def send_with_usage(message: Message) -> None:
            if message[_TYPE] == _RESPONSE_START:
                usage = state.start()
                if usage:
                    kept = [
                        header
                        for header in message.get("headers") or ()
                        if _text(header[0]).lower() not in usage
                    ]
                    kept.extend((name.encode(), value.encode()) for name, value in usage.items())
                    message = {**message, "headers": kept}
            await send(message)

        try:
            await self.app(_verified_scope(scope, context, state), receive_again, send_with_usage)
        except FartherShoreError as error:
            if not state.is_open() or not adapter.answers(error):
                adapter.abandon(state, context)
                raise
            # Usage the handler reported before refusing rides the refusal.
            await _respond(send, *adapter.refusal(error), state.start())
        except BaseException:
            adapter.abandon(state, context)
            raise
        else:
            adapter.abandon(state, context)
        finally:
            context.finish()

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        path, query = _target(scope)
        try:
            context = await self.client.verify_request_async(
                IncomingRequest(method=_GET, path=path, raw_query=query, headers=_headers(scope))
            )
        except FartherShoreError as error:
            adapter.log_refused(self.client, error)
            if _WEBSOCKET_DENIAL in (scope.get(_EXTENSIONS) or {}):
                # The server can answer the handshake over HTTP, so the caller
                # sees the same status and body as for any refused request.
                await _respond(
                    send, *adapter.refusal(error), {}, start=_DENIAL_START, content=_DENIAL_BODY
                )
                return
            # Otherwise the server turns the close into a bare 403.
            await send({_TYPE: _WEBSOCKET_CLOSE, "code": _POLICY_VIOLATION})
            return
        try:
            await self.app(_verified_scope(scope, context), receive, send)
        finally:
            context.finish()

    async def _webhook(
        self, scope: Scope, receive: Receive, send: Send, headers: dict[str, str]
    ) -> None:
        body: bytes | None = b""
        if scope["method"] == _POST:
            declared = adapter.declared_length(headers.get(adapter.CONTENT_LENGTH_HEADER))
            if declared is not None and declared > adapter.WEBHOOK_MAX_BODY_BYTES:
                body = None
            else:
                body = await _read_body(receive, adapter.WEBHOOK_MAX_BODY_BYTES)
        response = await self.client.handle_webhook_async(scope["method"], headers, body)
        await _respond(
            send, response.status, adapter.json_body(response.body), dict(response.headers)
        )


def _verified_scope(
    scope: Scope, context: Context, state: adapter.ResponseState | None = None
) -> Scope:
    verified = dict(scope)
    verified[_RESPONSE_KEY] = state
    verified["headers"] = [
        header
        for header in scope.get("headers") or ()
        if header[0][:5].lower().replace(b"_", b"-") != _PLATFORM_PREFIX
    ]
    verified[_STATE] = {**(scope.get(_STATE) or {}), adapter.CONTEXT_KEY: context}
    return verified
