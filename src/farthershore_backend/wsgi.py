"""WSGI middleware: Flask, Pyramid, Bottle and any other WSGI app.

Wrap the app once, around every route the gateway calls::

    from farthershore_backend import Client
    from farthershore_backend.wsgi import FartherShoreMiddleware, get_context

    app = FartherShoreMiddleware(app, Client())
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Iterable, Iterator
from types import TracebackType
from typing import Any, Optional, Union
from urllib.parse import quote

from . import MAX_BODY_BYTES, Client, Context, FartherShoreError, Request, adapter, body_hash_exempt

__all__ = [
    "FartherShoreMiddleware",
    "drain",
    "get_context",
    "headers",
    "read_body",
    "strip_platform_headers",
    "target",
]

Environ = dict[str, Any]
_ExcInfo = Union[tuple[type[BaseException], BaseException, TracebackType], tuple[None, None, None]]
StartResponse = Callable[..., Callable[[bytes], object]]
WSGIApp = Callable[[Environ, StartResponse], Iterable[bytes]]

_ENVIRON_KEY = "farthershore.context"
_logger = logging.getLogger("farthershore_backend")


def get_context(environ: Any) -> Context | None:
    """Return the verified request the middleware attached, or ``None``.

    Takes a WSGI environ, or any object with an ``environ`` attribute such as
    a Flask or Werkzeug request. Pass the result to
    :func:`farthershore_backend.require_principal` to refuse a request with
    no caller.
    """
    environ = getattr(environ, "environ", environ)
    context = environ.get(_ENVIRON_KEY) if isinstance(environ, dict) else None
    return context if isinstance(context, Context) else None


def _text(value: str) -> str:
    # WSGI hands over header and path bytes decoded as latin-1.
    return value.encode("latin-1", "replace").decode("utf-8", "surrogateescape")


def target(environ: Environ) -> tuple[str, str]:
    """Return the path and query of a request as they were sent.

    ``PATH_INFO`` is percent-decoded, so the raw request target is used where
    the server provides it. Without one the path is re-encoded, which cannot
    tell an encoded ``/`` from a literal one.
    """
    for key in ("RAW_URI", "REQUEST_URI"):
        raw = environ.get(key)
        if isinstance(raw, str) and raw.startswith("/"):
            path, _, query = raw.partition("?")
            return _text(path), _text(query)
    path = environ.get("SCRIPT_NAME", "") + environ.get("PATH_INFO", "")
    encoded = quote(path.encode("latin-1", "replace"), safe="/!$&'()*+,;=:@")
    return encoded or "/", _text(environ.get("QUERY_STRING", ""))


def headers(environ: Environ) -> dict[str, str]:
    """Return the request headers of an environ, with lower-case names."""
    found: dict[str, str] = {}
    for key, value in environ.items():
        if key.startswith("HTTP_") and isinstance(value, str):
            found[key[5:].replace("_", "-").lower()] = _text(value)
    for key, name in (("CONTENT_TYPE", "content-type"), ("CONTENT_LENGTH", "content-length")):
        value = environ.get(key)
        if isinstance(value, str) and value:
            found[name] = value
    return found


def read_body(environ: Environ, limit: int) -> bytes | None:
    """Read the request body and leave it readable again.

    Returns ``None``, without buffering, when the body is larger than
    ``limit``.
    """
    declared = adapter.declared_length(environ.get("CONTENT_LENGTH") or None)
    stream = environ.get("wsgi.input")
    if declared is not None:
        if declared > limit:
            return None
        body = stream.read(declared) if stream is not None and declared else b""
    elif environ.get("wsgi.input_terminated") and stream is not None:
        body = stream.read(limit + 1)
        if len(body) > limit:
            return None
    else:
        # No declared body: what was verified is an empty one, so that is
        # what the app must read.
        body = b""
    environ["wsgi.input"] = io.BytesIO(body)
    environ["CONTENT_LENGTH"] = str(len(body))
    return body


def drain(environ: Environ, limit: int = 64 * 1024) -> None:
    """Discard a small request body that is not going to be read.

    Some servers reset the connection when a response is sent with request
    bytes still unread, and the caller then never sees the refusal.
    """
    declared = adapter.declared_length(environ.get("CONTENT_LENGTH") or None)
    stream = environ.get("wsgi.input")
    if declared and declared <= limit and stream is not None:
        try:
            stream.read(declared)
        except Exception as error:
            _logger.debug("an unread request body could not be discarded: %s", error)


def strip_platform_headers(environ: Environ) -> None:
    """Remove every inbound ``x-fs-*`` header from an environ."""
    for key in [key for key in environ if key.startswith("HTTP_X_FS_")]:
        del environ[key]


def _respond(
    start_response: StartResponse, status: int, body: bytes, extra: Optional[dict[str, str]] = None
) -> list[bytes]:
    reason = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 405: "Method Not Allowed"}
    reason.update({413: "Content Too Large", 200: "OK", 500: "Internal Server Error"})
    start_response(
        f"{status} {reason.get(status, 'Error')}",
        [
            ("Content-Type", adapter.JSON_CONTENT_TYPE),
            ("Content-Length", str(len(body))),
            *(extra or {}).items(),
        ],
    )
    return [body]


class FartherShoreMiddleware:
    """Verify every request before it reaches the app.

    A request that fails is answered with the error's status and the JSON
    body ``{"error": "<code>"}``; the app is not called.

    For a request that passes, the middleware attaches the verified
    :class:`~farthershore_backend.Context` (read it with :func:`get_context`),
    removes the inbound ``x-fs-*`` headers so the context is the only source
    of identity, and leaves the body readable as usual. A body whose content
    type is exempt from hashing is not read at all.

    A :class:`~farthershore_backend.FartherShoreError` raised by the app
    before the response starts is answered the same way.

    Mount it outermost, around every route the gateway calls. It also
    answers platform webhooks on ``POST /_fs/webhooks``.

    Args:
        app: The WSGI app to protect.
        client: The client to verify with. Defaults to ``Client()``, which
            reads ``FS_SECRET_KEY``.
    """

    def __init__(self, app: WSGIApp, client: Client | None = None) -> None:
        self.app = app
        self.client = client if client is not None else Client()

    def __call__(self, environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
        """Handle one request as a WSGI application."""
        if get_context(environ) is not None:
            return self.app(environ, start_response)
        path, query = target(environ)
        request_headers = headers(environ)
        method = environ.get("REQUEST_METHOD", "GET")
        if path == adapter.WEBHOOK_PATH:
            return self._webhook(environ, start_response, method, request_headers)

        state = adapter.ResponseState()
        body: bytes | None = None
        exempt = False
        try:
            # An unsigned request is refused before any of its body is read.
            if request_headers.get(adapter.SIGNATURE_HEADER):
                if body_hash_exempt(request_headers.get("content-type")):
                    exempt = True
                else:
                    body = read_body(environ, MAX_BODY_BYTES)
                    if body is None:
                        raise adapter.too_large()
            context = self.client.verify_request(
                Request(
                    method=method,
                    path=path,
                    raw_query=query,
                    headers=request_headers,
                    body=body,
                    body_exempt=exempt,
                    response=state,
                )
            )
        except FartherShoreError as error:
            if body is None:
                drain(environ)
            return _respond(start_response, *adapter.refusal(error))

        strip_platform_headers(environ)
        environ[_ENVIRON_KEY] = context

        def start_with_usage(
            status: str, response_headers: list[tuple[str, str]], exc_info: _ExcInfo | None = None
        ) -> Callable[[bytes], object]:
            usage = state.start()
            if usage:
                response_headers = [
                    header for header in response_headers if header[0].lower() not in usage
                ]
                response_headers.extend(usage.items())
            if exc_info is not None:
                return start_response(status, response_headers, exc_info)
            return start_response(status, response_headers)

        def refuse(error: FartherShoreError) -> list[bytes]:
            # Usage the handler reported before refusing rides the refusal.
            return _respond(start_response, *adapter.refusal(error), state.start())

        try:
            result = self.app(environ, start_with_usage)
        except FartherShoreError as error:
            try:
                if not state.is_open():
                    raise
                return refuse(error)
            finally:
                context.finish()
        except BaseException:
            _abandon(state, context)
            context.finish()
            raise
        return _Body(result, context, state, refuse)

    def _webhook(
        self,
        environ: Environ,
        start_response: StartResponse,
        method: str,
        request_headers: dict[str, str],
    ) -> Iterable[bytes]:
        body: bytes | None = b""
        if method == "POST":
            body = read_body(environ, adapter.WEBHOOK_MAX_BODY_BYTES)
        if body is None:
            return _respond(start_response, 413, adapter.json_body({"error": "payload_too_large"}))
        response = self.client.handle_webhook(method, request_headers, body)
        return _respond(
            start_response,
            response.status,
            adapter.json_body(response.body),
            dict(response.headers),
        )


def _abandon(state: adapter.ResponseState, context: Context) -> None:
    """Drop usage stamped for a response that was never sent."""
    if state.is_open():
        state.start()
        context.discard()


class _Body:
    """The app's response body. Settles the stream meter when the response ends.

    A server calls ``close`` when it is done with the body, including when
    the client went away. Some development servers skip that call after a
    connection reset, so the meter is also settled when iteration ends or the
    iterator is discarded.
    """

    def __init__(
        self,
        result: Iterable[bytes],
        context: Context,
        state: adapter.ResponseState,
        refuse: Callable[[FartherShoreError], list[bytes]],
    ) -> None:
        self._result = result
        self._context = context
        self._state = state
        self._refuse = refuse
        self._closed = False

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield from self._result
        except FartherShoreError as error:
            if not self._state.is_open():
                raise
            yield from self._refuse(error)
        except BaseException:
            _abandon(self._state, self._context)
            raise
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._result, "close", None)
            if close is not None:
                close()
        finally:
            _abandon(self._state, self._context)
            self._context.finish()
