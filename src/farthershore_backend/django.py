"""Django integration.

Add the middleware first in ``MIDDLEWARE``::

    MIDDLEWARE = [
        "farthershore_backend.django.FartherShoreMiddleware",
        ...
    ]

and set ``FARTHERSHORE_CLIENT`` in settings to the
:class:`~farthershore_backend.Client` it verifies with::

    FARTHERSHORE_CLIENT = Client()

Creating a client needs the secret key. Where settings are also imported
without it, as by ``collectstatic`` in an image build, name a function that
creates the client instead. It is called when Django loads its middleware::

    FARTHERSHORE_CLIENT = "myproject.farthershore.client"

It verifies every request and sets ``request.farthershore``::

    from farthershore_backend import require_principal
    from farthershore_backend.django import get_context

    def create_widget(request):
        caller = require_principal(get_context(request), permission="widgets:write")
        ...
"""

from __future__ import annotations

import functools
import io
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from typing import Any, TypeVar

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.conf import settings
from django.core.signals import got_request_exception
from django.http import HttpRequest, HttpResponse
from django.http.request import RawPostDataException
from django.http.response import HttpResponseBase
from django.utils.module_loading import import_string

from . import (
    MAX_BODY_BYTES,
    Client,
    ConfigurationError,
    Context,
    FartherShoreError,
    IncomingRequest,
    adapter,
    body_hash_exempt,
    require_principal,
    wsgi,
)

__all__ = ["CLIENT_SETTING", "FartherShoreMiddleware", "get_context", "requires"]

_View = TypeVar("_View", bound=Callable[..., Any])

CLIENT_SETTING = "FARTHERSHORE_CLIENT"
"""The Django setting that holds the :class:`~farthershore_backend.Client` to verify with."""

_ATTRIBUTE = adapter.CONTEXT_KEY
_RESPONSE_ATTRIBUTE = "_" + adapter.CONTEXT_KEY + "_response"
_SIGNAL_ID = __name__ + ".abandon"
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


def requires(permission: str) -> Callable[[_View], _View]:
    """Return a decorator for a view that requires a caller holding ``permission``.

    A request with no caller is answered with 401 ``principal_required``; a
    caller without the permission with 403 ``permission_denied``::

        @requires("widgets:write")
        def create_widget(request): ...
    """

    def decorate(view: _View) -> _View:
        if iscoroutinefunction(view):

            @functools.wraps(view)
            async def guarded_async(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
                require_principal(get_context(request), permission=permission)
                return await view(request, *args, **kwargs)

            return guarded_async  # type: ignore[return-value]

        @functools.wraps(view)
        def guarded(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
            require_principal(get_context(request), permission=permission)
            return view(request, *args, **kwargs)

        return guarded  # type: ignore[return-value]

    return decorate


def _abandon(sender: Any, request: HttpRequest | None = None, **extra: Any) -> None:  # noqa: ARG001
    """Drop the usage of a request Django is about to answer with its own 500.

    Django turns an unhandled exception into a response below the middleware,
    which therefore never sees it raised.
    """
    if request is None:
        return
    context = get_context(request)
    state = getattr(request, _RESPONSE_ATTRIBUTE, None)
    if context is not None and isinstance(state, adapter.ResponseState):
        adapter.abandon(state, context)


def _configured_client() -> Client:
    """Return the client the settings name.

    The setting holds a client, a function that returns one, or the dotted
    path of either. The last two are resolved here, when Django loads its
    middleware, so settings can be imported without the secret key.
    """
    configured = getattr(settings, CLIENT_SETTING, None)
    if isinstance(configured, str):
        configured = import_string(configured)
    if not isinstance(configured, Client) and callable(configured):
        configured = configured()
    if not isinstance(configured, Client):
        raise ConfigurationError(
            f"set {CLIENT_SETTING} in settings to the farthershore_backend.Client the "
            "middleware verifies with, a function that returns it, or the dotted path of either"
        )
    return configured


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
        path = adapter.quote_path(request.path)
    return path, _text(scope.get("query_string") or b""), headers


def _buffer_chunked(request: HttpRequest, limit: int) -> bool:
    """Let Django read a chunked body under WSGI. False when it is too large.

    Django reads a request with no ``Content-Length`` as empty there, so the
    view would lose a body the platform signed. Under ASGI it reads it all.
    """
    if hasattr(request, "scope") or hasattr(request, "_body") or request._read_started:
        return True
    body = wsgi.read_body(request.META, limit)
    if body is None:
        return False
    request._stream = io.BytesIO(body)
    return True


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
    answered the same way. Usage a view reported before it failed with any
    other exception is dropped: the caller got a 500, not a result. Platform
    webhooks are answered on ``POST /_fs/webhooks``.

    It works under WSGI and ASGI. List it before any middleware that reads
    the request.

    Raises:
        ConfigurationError: ``FARTHERSHORE_CLIENT`` does not give a
            :class:`~farthershore_backend.Client`.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Callable[[HttpRequest], Any]) -> None:
        self.get_response = get_response
        self.client: Client = _configured_client()
        got_request_exception.connect(_abandon, dispatch_uid=_SIGNAL_ID)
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
            proof = self.client.check_signature(prepared)
        except FartherShoreError as error:
            return self._refuse_unread(request, prepared, error)
        prepared = self._read(request, replace(prepared, proof=proof))
        if isinstance(prepared, HttpResponseBase):
            return prepared
        try:
            context = self.client.verify_request(prepared)
        except FartherShoreError as error:
            return self._refuse_unread(request, prepared, error)
        self._attach(request, context, prepared)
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
            answer = await self.client.handle_webhook_async(request.method or "", headers, body)
            return _json(answer.status, adapter.json_body(answer.body), dict(answer.headers))
        try:
            proof = await self.client.check_signature_async(prepared)
        except FartherShoreError as error:
            return self._refuse_unread(request, prepared, error)
        prepared = self._read(request, replace(prepared, proof=proof))
        if isinstance(prepared, HttpResponseBase):
            return prepared
        try:
            context = await self.client.verify_request_async(prepared)
        except FartherShoreError as error:
            return self._refuse_unread(request, prepared, error)
        self._attach(request, context, prepared)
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

    def _prepare(self, request: HttpRequest) -> IncomingRequest | None:
        """Describe the request, its body unread. ``None`` means the webhook path."""
        path, query, headers = _describe(request)
        if self.client.public_path(path) == adapter.WEBHOOK_PATH:
            return None
        return IncomingRequest(
            method=request.method or _GET,
            path=path,
            raw_query=query,
            headers=headers,
            response=adapter.ResponseState(),
        )

    def _read(
        self, request: HttpRequest, prepared: IncomingRequest
    ) -> IncomingRequest | HttpResponse:
        """Add the body to a request whose signature is proven.

        Any other request is refused before this is called, so none of its
        body is read here.
        """
        headers = prepared.headers
        if body_hash_exempt(headers.get(adapter.CONTENT_TYPE_HEADER)):
            return replace(prepared, body_exempt=True)
        declared = adapter.declared_length(headers.get(adapter.CONTENT_LENGTH_HEADER))
        if declared is not None and declared > MAX_BODY_BYTES:
            return self._refuse_too_large()
        if declared is None and not _buffer_chunked(request, MAX_BODY_BYTES):
            return self._refuse_too_large()
        try:
            body = request.body
        except RawPostDataException:
            # A middleware listed earlier read the request's stream.
            error = adapter.read_first()
            adapter.log_refused(self.client, error)
            return _refuse(error)
        return replace(prepared, body=body)

    def _refuse_too_large(self) -> HttpResponse:
        error = adapter.too_large()
        adapter.log_refused(self.client, error)
        return _refuse(error)

    def _refuse_unread(
        self, request: HttpRequest, prepared: IncomingRequest, error: FartherShoreError
    ) -> HttpResponse:
        # Under WSGI, a small body left unread can reset the connection
        # before the caller reads the refusal.
        if prepared.body is None and not hasattr(request, "scope"):
            wsgi.drain(request.META)
        adapter.log_refused(self.client, error)
        return _refuse(error)

    @staticmethod
    def _attach(request: HttpRequest, context: Context, prepared: IncomingRequest) -> None:
        _strip(request)
        setattr(request, _ATTRIBUTE, context)
        setattr(request, _RESPONSE_ATTRIBUTE, prepared.response)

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

    @staticmethod
    def _webhook_body(request: HttpRequest) -> bytes | None:
        """Return the body of a delivery, or ``None`` when it is over the limit."""
        if request.method != _POST:
            return b""
        declared = adapter.declared_length(_describe(request)[2].get(adapter.CONTENT_LENGTH_HEADER))
        if declared is not None and declared > adapter.WEBHOOK_MAX_BODY_BYTES:
            return None
        if declared is None and not _buffer_chunked(request, adapter.WEBHOOK_MAX_BODY_BYTES):
            wsgi.drain_chunked_webhook(request.META)
            return None
        body: bytes = request.body
        return body

    def _webhook_response(
        self, request: HttpRequest, handle: Callable[[bytes | None], Any]
    ) -> HttpResponse:
        answer = handle(self._webhook_body(request))
        return _json(answer.status, adapter.json_body(answer.body), dict(answer.headers))
