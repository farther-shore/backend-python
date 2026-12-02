"""Django integration.

Add the middleware first in ``MIDDLEWARE``::

    MIDDLEWARE = [
        "farthershore_backend.django.FartherShoreMiddleware",
        ...
    ]

and set ``FARTHERSHORE_CLIENT`` in settings to the
:class:`~farthershore_backend.Client` it verifies with::

    FARTHERSHORE_CLIENT = Client()

It verifies every request and sets ``request.farthershore``::

    from farthershore_backend import require_principal
    from farthershore_backend.django import get_context

    def create_widget(request):
        caller = require_principal(get_context(request), permission="widgets:write")
        ...
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.http.response import HttpResponseBase

from . import (
    MAX_BODY_BYTES,
    Client,
    ConfigurationError,
    Context,
    FartherShoreError,
    IncomingRequest,
    adapter,
    body_hash_exempt,
    wsgi,
)

__all__ = ["CLIENT_SETTING", "FartherShoreMiddleware", "get_context"]

CLIENT_SETTING = "FARTHERSHORE_CLIENT"
"""The Django setting that holds the :class:`~farthershore_backend.Client` to verify with."""

_ATTRIBUTE = adapter.CONTEXT_KEY
_GET = "GET"
_POST = "POST"


def get_context(request: HttpRequest) -> Context | None:
    """Return the verified request the middleware attached, or ``None``.

    Pass it to :func:`farthershore_backend.require_principal` to require a
    caller.
    """
    context = getattr(request, _ATTRIBUTE, None)
    if isinstance(context, Context):
        return context
    return None


def _json(status: int, body: bytes, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        body, status=status, content_type=adapter.JSON_CONTENT_TYPE, headers=headers
    )


def _refuse(error: FartherShoreError) -> HttpResponse:
    return _json(*adapter.refusal(error))


def _text(value: bytes | str) -> str:
    # Django's test client puts text where an ASGI server puts bytes.
    if isinstance(value, str):
        return value
    return value.decode("utf-8", "surrogateescape")


def _describe(request: HttpRequest) -> tuple[str, str, dict[str, str]]:
    """Return the path, query and headers of a request as they were sent."""
    scope: dict[str, Any] | None = getattr(request, "scope", None)
    if scope is None:
        path, query = wsgi.target(request.META)
        return path, query, wsgi.headers(request.META)
    headers: dict[str, str] = {}
    for name, value in scope.get("headers") or ():
        headers.setdefault(_text(name).lower(), _text(value))
    raw_path = scope.get("raw_path")
    if raw_path:
        path = _text(raw_path).split("?", 1)[0]
    else:
        path = wsgi.target({"PATH_INFO": request.path})[0]
    return path, _text(scope.get("query_string") or b""), headers


def _strip(request: HttpRequest) -> None:
    wsgi.strip_platform_headers(request.META)
    request.__dict__.pop("headers", None)
    scope: dict[str, Any] | None = getattr(request, "scope", None)
    if scope is not None:
        scope["headers"] = [
            header
            for header in scope.get("headers") or ()
            if not adapter.is_platform_header(_text(header[0]))
        ]


class _Stream:
    def __init__(self, parts: Any, context: Context) -> None:
        self._parts = parts
        self._context = context

    def close(self) -> None:
        self._context.finish()


class _SyncStream(_Stream):
    def __iter__(self) -> Iterator[bytes]:
        try:
            yield from self._parts
        finally:
            self._context.finish()


class _AsyncStream(_Stream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for part in self._parts:
                yield part
        finally:
            self._context.finish()


class FartherShoreMiddleware:
    """Verify every request before it reaches a view.

    A request that fails is answered with the error's status and the JSON
    body ``{"error": "<code>"}``; no view runs.

    For a request that passes, the middleware sets ``request.farthershore``
    to the verified :class:`~farthershore_backend.Context` and removes the
    inbound ``x-fs-*`` headers so the context is the only source of identity.
    ``request.body`` and ``request.POST`` work as usual. A body whose content
    type is exempt from hashing is not read at all.

    A :class:`~farthershore_backend.FartherShoreError` raised by a view is
    answered the same way. Platform webhooks are answered on
    ``POST /_fs/webhooks``.

    It works under WSGI and ASGI. List it before any middleware that reads
    the request.

    Raises:
        ConfigurationError: ``FARTHERSHORE_CLIENT`` is not set to a
            :class:`~farthershore_backend.Client`.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Callable[[HttpRequest], Any]) -> None:
        self.get_response = get_response
        configured = getattr(settings, CLIENT_SETTING, None)
        if not isinstance(configured, Client):
            raise ConfigurationError(
                f"set {CLIENT_SETTING} in settings to the farthershore_backend.Client "
                "the middleware verifies with"
            )
        self.client: Client = configured
        self._is_async = iscoroutinefunction(get_response)
        if self._is_async:
            markcoroutinefunction(self)

    def __call__(self, request: HttpRequest) -> Any:
        """Handle one request, returning a response or an awaitable of one."""
        if self._is_async:
            return self._call_async(request)
        if get_context(request) is not None:
            return self.get_response(request)
        prepared = self._prepare(request)
        if isinstance(prepared, HttpResponseBase):
            return prepared
        if prepared is None:
            headers = _describe(request)[2]
            return self._webhook_response(
                request,
                lambda body: self.client.handle_webhook(request.method or "", headers, body),
            )
        try:
            context = self.client.verify_request(prepared)
        except FartherShoreError as error:
            return self._refuse_unread(request, prepared, error)
        self._attach(request, context)
        try:
            response = self.get_response(request)
        except BaseException:
            # Nothing was sent, so nothing the request reported is recorded.
            context.discard()
            raise
        return self._finish(response, context, prepared)

    async def _call_async(self, request: HttpRequest) -> Any:
        if get_context(request) is not None:
            return await self.get_response(request)
        prepared = self._prepare(request)
        if isinstance(prepared, HttpResponseBase):
            return prepared
        if prepared is None:
            headers = _describe(request)[2]
            body = self._webhook_body(request)
            if isinstance(body, HttpResponseBase):
                return body
            answer = await self.client.handle_webhook_async(request.method or "", headers, body)
            return _json(answer.status, adapter.json_body(answer.body), dict(answer.headers))
        try:
            context = await self.client.verify_request_async(prepared)
        except FartherShoreError as error:
            return self._refuse_unread(request, prepared, error)
        self._attach(request, context)
        try:
            response = await self.get_response(request)
        except BaseException:
            # Nothing was sent, so nothing the request reported is recorded.
            context.discard()
            raise
        return self._finish(response, context, prepared)

    def process_exception(
        self,
        request: HttpRequest,  # noqa: ARG002
        exception: Exception,
    ) -> HttpResponse | None:
        """Answer a :class:`~farthershore_backend.FartherShoreError` raised by a view."""
        if isinstance(exception, FartherShoreError) and adapter.answers(exception):
            return _refuse(exception)
        return None

    def _prepare(self, request: HttpRequest) -> IncomingRequest | HttpResponse | None:
        """Describe the request for verification. ``None`` means the webhook path."""
        path, query, headers = _describe(request)
        if path == adapter.WEBHOOK_PATH:
            return None
        body: bytes | None = None
        exempt = False
        # An unsigned request is refused before any of its body is read.
        if headers.get(adapter.SIGNATURE_HEADER):
            if body_hash_exempt(headers.get(adapter.CONTENT_TYPE_HEADER)):
                exempt = True
            else:
                declared = adapter.declared_length(headers.get(adapter.CONTENT_LENGTH_HEADER))
                if declared is not None and declared > MAX_BODY_BYTES:
                    return _refuse(adapter.too_large())
                body = request.body
        return IncomingRequest(
            method=request.method or _GET,
            path=path,
            raw_query=query,
            headers=headers,
            body=body,
            body_exempt=exempt,
            response=adapter.ResponseState(),
        )

    @staticmethod
    def _refuse_unread(
        request: HttpRequest, prepared: IncomingRequest, error: FartherShoreError
    ) -> HttpResponse:
        # Under WSGI, a small body left unread can reset the connection
        # before the caller reads the refusal.
        if prepared.body is None and not hasattr(request, "scope"):
            wsgi.drain(request.META)
        return _refuse(error)

    @staticmethod
    def _attach(request: HttpRequest, context: Context) -> None:
        _strip(request)
        setattr(request, _ATTRIBUTE, context)

    @staticmethod
    def _finish(response: Any, context: Context, prepared: IncomingRequest) -> Any:
        state = prepared.response
        assert isinstance(state, adapter.ResponseState)
        if getattr(response, "streaming", False):
            parts = response.streaming_content
            if response.is_async:
                response.streaming_content = _AsyncStream(parts, context)
            else:
                response.streaming_content = _SyncStream(parts, context)
        else:
            context.finish()
        for name, value in state.start().items():
            response.headers[name] = value
        return response

    def _webhook_body(self, request: HttpRequest) -> bytes | HttpResponse:
        if request.method != _POST:
            return b""
        declared = adapter.declared_length(_describe(request)[2].get(adapter.CONTENT_LENGTH_HEADER))
        if declared is not None and declared > adapter.WEBHOOK_MAX_BODY_BYTES:
            return _json(*adapter.payload_too_large())
        return request.body

    def _webhook_response(
        self, request: HttpRequest, handle: Callable[[bytes], Any]
    ) -> HttpResponse:
        body = self._webhook_body(request)
        if isinstance(body, HttpResponseBase):
            return body
        answer = handle(body)
        return _json(answer.status, adapter.json_body(answer.body), dict(answer.headers))
