"""WSGI middleware: Flask, Pyramid, Bottle and any other WSGI app.

Wrap the app once, around every route the gateway calls::

    from farthershore_backend import Client
    from farthershore_backend.wsgi import FartherShoreMiddleware, get_context

    fs = Client()
    app = FartherShoreMiddleware(app, client=fs)
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from types import TracebackType
from typing import Any, Union

from . import (
    MAX_BODY_BYTES,
    Client,
    Context,
    FartherShoreError,
    IncomingRequest,
    adapter,
    body_hash_exempt,
)

__all__ = [
    "FartherShoreMiddleware",
    "abandon",
    "drain",
    "drain_chunked_webhook",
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

_ENVIRON_KEY = adapter.CONTEXT_KEY + ".context"
_RESPONSE_KEY = adapter.CONTEXT_KEY + ".response"
_logger = logging.getLogger(__package__)
_HTTP_PREFIX = "HTTP_"
_PLATFORM_PREFIX = _HTTP_PREFIX + adapter.PLATFORM_HEADER_PREFIX.upper().replace("-", "_")
_GET = "GET"
_POST = "POST"
# The environ keys this module reads.
_RAW_TARGETS = ("RAW_URI", "REQUEST_URI")
_SCRIPT_NAME = "SCRIPT_NAME"
_PATH_INFO = "PATH_INFO"
_QUERY_STRING = "QUERY_STRING"
_CONTENT_TYPE = "CONTENT_TYPE"
_CONTENT_LENGTH = "CONTENT_LENGTH"
_INPUT = "wsgi.input"
_INPUT_TERMINATED = "wsgi.input_terminated"
_FILE_WRAPPER = "wsgi.file_wrapper"
_REQUEST_METHOD = "REQUEST_METHOD"
_RESPONSE_CONTENT_TYPE = "Content-Type"
_RESPONSE_CONTENT_LENGTH = "Content-Length"
# How much more of a chunked webhook over the size limit is read and discarded.
_WEBHOOK_DRAIN_BYTES = 2 * adapter.WEBHOOK_MAX_BODY_BYTES
_DISCARD_CHUNK = 64 * 1024
_REASONS = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    405: "Method Not Allowed",
    413: "Content Too Large",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


def get_context(environ: Any) -> Context | None:
    """Return the verified request the middleware attached, or ``None``.

    Takes a WSGI environ, or any object with an ``environ`` attribute such as
    a Flask or Werkzeug request. Pass the result to
    :func:`farthershore_backend.require_principal` to refuse a request with
    no caller.
    """
    environ = getattr(environ, "environ", environ)
    if not isinstance(environ, dict):
        return None
    context = environ.get(_ENVIRON_KEY)
    if isinstance(context, Context):
        return context
    return None


def abandon(environ: Any) -> None:
    """Drop the usage a request reported, when its handler failed unanswered.

    A framework that turns an unhandled exception into a 500 inside the app
    never lets the middleware see it. Call this from the framework's hook for
    such an exception, as the Flask extension does, so that the caller is not
    billed for a response the handler never produced.
    """
    environ = getattr(environ, "environ", environ)
    context = get_context(environ)
    if context is None:
        return
    state = environ.get(_RESPONSE_KEY)
    if isinstance(state, adapter.ResponseState):
        adapter.abandon(state, context)


def _text(value: str) -> str:
    # WSGI hands over header and path bytes decoded as latin-1.
    return value.encode("latin-1", "replace").decode("utf-8", "surrogateescape")


def target(environ: Environ) -> tuple[str, str]:
    """Return the path and query of a request as they were sent.

    ``PATH_INFO`` is percent-decoded, so the raw request target is used where
    the server provides it. Without one the path is re-encoded, which cannot
    tell an encoded ``/`` from a literal one.
    """
    for key in _RAW_TARGETS:
        raw = environ.get(key)
        if isinstance(raw, str) and raw.startswith("/"):
            path, _, query = raw.partition("?")
            return _text(path), _text(query)
    path = environ.get(_SCRIPT_NAME, "") + environ.get(_PATH_INFO, "")
    encoded = adapter.quote_path(path.encode("latin-1", "replace"))
    return encoded or "/", _text(environ.get(_QUERY_STRING, ""))


def headers(environ: Environ) -> dict[str, str]:
    """Return the request headers of an environ, with lower-case names."""
    found: dict[str, str] = {}
    for key, value in environ.items():
        if key.startswith(_HTTP_PREFIX) and isinstance(value, str):
            found[key[len(_HTTP_PREFIX) :].replace("_", "-").lower()] = _text(value)
    for key, name in (
        (_CONTENT_TYPE, adapter.CONTENT_TYPE_HEADER),
        (_CONTENT_LENGTH, adapter.CONTENT_LENGTH_HEADER),
    ):
        value = environ.get(key)
        if isinstance(value, str) and value:
            found[name] = value
    return found


def read_body(environ: Environ, limit: int) -> bytes | None:
    """Read the request body and leave it readable again.

    Returns ``None``, without buffering, when the body is larger than
    ``limit``.

    Raises:
        FartherShoreError: Fewer bytes are left than the request declared.
    """
    declared = adapter.declared_length(environ.get(_CONTENT_LENGTH) or None)
    stream = environ.get(_INPUT)
    body = b""
    if declared is not None:
        if declared > limit:
            return None
        if stream is not None and declared:
            body = stream.read(declared)
        if len(body) < declared:
            # Something read the body before the SDK did. Verifying what is
            # left would accept a body added to a request signed as empty.
            raise adapter.already_read(declared - len(body))
    elif environ.get(_INPUT_TERMINATED) and stream is not None:
        body = stream.read(limit + 1)
        if len(body) > limit:
            return None
    # With no declared body, what was verified is an empty one, so that is
    # what the app must read.
    environ[_INPUT] = io.BytesIO(body)
    environ[_CONTENT_LENGTH] = str(len(body))
    return body


def drain(environ: Environ, limit: int = 64 * 1024) -> None:
    """Discard a small request body that is not going to be read.

    Some servers reset the connection when a response is sent with request
    bytes still unread, and the caller then never sees the refusal.
    """
    declared = adapter.declared_length(environ.get(_CONTENT_LENGTH) or None)
    stream = environ.get(_INPUT)
    if declared and declared <= limit and stream is not None:
        _discard(stream, declared)


def drain_chunked_webhook(environ: Environ) -> None:
    """Discard a bounded rest of a chunked webhook that is over the size limit.

    Its size is only known once it has been read that far, while the sender is
    still sending. A body that declares its length is refused unread instead.
    """
    stream = environ.get(_INPUT)
    if environ.get(_INPUT_TERMINATED) and not environ.get(_CONTENT_LENGTH) and stream is not None:
        _discard(stream, _WEBHOOK_DRAIN_BYTES)


def _discard(stream: Any, size: int) -> None:
    """Read up to ``size`` bytes for nothing, a little at a time."""
    try:
        while size > 0:
            chunk = stream.read(min(size, _DISCARD_CHUNK))
            if not chunk:
                return
            size -= len(chunk)
    except Exception as error:
        _logger.debug("an unread request body could not be discarded: %s", error)


def strip_platform_headers(environ: Environ) -> None:
    """Remove every inbound ``x-fs-*`` header from an environ."""
    for key in [key for key in environ if key.startswith(_PLATFORM_PREFIX)]:
        del environ[key]


def _respond(
    start_response: StartResponse, status: int, body: bytes, extra: dict[str, str] | None = None
) -> list[bytes]:
    start_response(
        f"{status} {_REASONS.get(status, 'Error')}",
        [
            (_RESPONSE_CONTENT_TYPE, adapter.JSON_CONTENT_TYPE),
            (_RESPONSE_CONTENT_LENGTH, str(len(body))),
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
        client: The client to verify with.
    """

    def __init__(self, app: WSGIApp, client: Client) -> None:
        self.app = app
        self.client = client

    def __call__(self, environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
        """Handle one request as a WSGI application."""
        if get_context(environ) is not None:
            return self.app(environ, start_response)
        path, query = target(environ)
        request_headers = headers(environ)
        method = environ.get(_REQUEST_METHOD, _GET)
        if self.client.public_path(path) == adapter.WEBHOOK_PATH:
            return self._webhook(environ, start_response, method, request_headers)

        state = adapter.ResponseState()
        body: bytes | None = None
        exempt = False
        unread = IncomingRequest(
            method=method, path=path, raw_query=query, headers=request_headers, response=state
        )
        try:
            # A request whose headers do not carry a valid signature is
            # refused before any of its body is read.
            proof = self.client.check_signature(unread)
            if body_hash_exempt(request_headers.get(adapter.CONTENT_TYPE_HEADER)):
                exempt = True
            else:
                body = read_body(environ, MAX_BODY_BYTES)
                if body is None:
                    raise adapter.too_large()
            context = self.client.verify_request(
                replace(unread, body=body, body_exempt=exempt, proof=proof)
            )
        except FartherShoreError as error:
            if body is None:
                drain(environ)
            adapter.log_refused(self.client, error)
            return _respond(start_response, *adapter.refusal(error))

        strip_platform_headers(environ)
        environ[_ENVIRON_KEY] = context
        environ[_RESPONSE_KEY] = state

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
                if not state.is_open() or not adapter.answers(error):
                    adapter.abandon(state, context)
                    raise
                return refuse(error)
            finally:
                context.finish()
        except BaseException:
            adapter.abandon(state, context)
            context.finish()
            raise
        return _watched(environ, result, context, state, refuse)

    def _webhook(
        self,
        environ: Environ,
        start_response: StartResponse,
        method: str,
        request_headers: dict[str, str],
    ) -> Iterable[bytes]:
        body: bytes | None = b""
        if method == _POST:
            try:
                body = read_body(environ, adapter.WEBHOOK_MAX_BODY_BYTES)
            except FartherShoreError as error:
                return _respond(start_response, *adapter.refusal(error))
            if body is None:
                drain_chunked_webhook(environ)
        response = self.client.handle_webhook(method, request_headers, body)
        return _respond(
            start_response,
            response.status,
            adapter.json_body(response.body),
            dict(response.headers),
        )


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
            if not self._state.is_open() or not adapter.answers(error):
                adapter.abandon(self._state, self._context)
                raise
            yield from self._refuse(error)
        except BaseException:
            adapter.abandon(self._state, self._context)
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
            adapter.abandon(self._state, self._context)
            self._context.finish()


def _watched(
    environ: Environ,
    result: Iterable[bytes],
    context: Context,
    state: adapter.ResponseState,
    refuse: Callable[[FartherShoreError], list[bytes]],
) -> Iterable[bytes]:
    """Return the app's body in a form that settles the request when it ends."""
    wrapper = environ.get(_FILE_WRAPPER)
    if isinstance(wrapper, type) and isinstance(result, wrapper) and not state.is_open():
        # A server recognises its own file wrapper by type and sends the file
        # itself. The response has started and a file reports nothing more, so
        # the request is settled now and the wrapper handed on untouched.
        context.finish()
        return result
    if hasattr(result, "__len__"):
        return _SizedBody(result, context, state, refuse)
    return _Body(result, context, state, refuse)


class _SizedBody(_Body):
    """A body whose number of parts is known, as the app's own was.

    A server sets ``Content-Length`` itself for a body of one part.
    """

    def __len__(self) -> int:
        return len(self._result)  # type: ignore[arg-type]
