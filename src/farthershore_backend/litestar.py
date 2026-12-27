"""Litestar integration.

Add the plugin, then wrap the app, so that every request is verified before
Litestar routes it::

    from litestar import Litestar, Request, get
    from farthershore_backend import Client, require_principal
    from farthershore_backend.litestar import (
        FartherShore,
        FartherShoreMiddleware,
        get_context,
        requires,
    )

    fs = Client()

    @get("/v1/widgets", guards=[requires("widgets:read")])
    async def list_widgets(request: Request) -> dict[str, str]:
        caller = require_principal(get_context(request))
        return {"org": caller.principal.org_id}

    litestar = Litestar([list_widgets], plugins=[FartherShore()])
    app = FartherShoreMiddleware(litestar, client=fs)

Serve ``app``. The wrapper is what verifies: Litestar's own middleware runs
only for a route it matched, so it would see neither an unknown path nor a
platform webhook.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from litestar import Response
from litestar.config.app import AppConfig
from litestar.connection import ASGIConnection
from litestar.exceptions import HTTPException
from litestar.plugins import InitPluginProtocol

from . import FartherShoreError, adapter, require_principal
from .asgi import FartherShoreMiddleware, abandon, get_context

__all__ = ["FartherShore", "FartherShoreMiddleware", "get_context", "requires"]

_SERVER_ERROR = 500
_INTERNAL_SERVER_ERROR = "Internal Server Error"


class FartherShore(InitPluginProtocol):
    """The Litestar plugin. Makes Litestar answer the way every adapter does.

    Litestar answers every exception itself, so the middleware around it
    never sees one. The plugin registers the handler that answers a
    :class:`~farthershore_backend.FartherShoreError` raised in a route or a
    guard with its status and ``{"error": "<code>"}``, and drops the usage a
    route reported before it failed with any other exception.
    """

    def on_app_init(self, app_config: AppConfig) -> AppConfig:
        """Register the error handler and the exception hook."""
        handlers = dict(app_config.exception_handlers or {})
        handlers.setdefault(FartherShoreError, _refuse)
        app_config.exception_handlers = handlers
        app_config.after_exception.append(_abandon)
        return app_config


def _refuse(request: Any, error: Exception) -> Response[Any]:  # noqa: ARG001
    if isinstance(error, FartherShoreError) and adapter.answers(error):
        status, body = adapter.refusal(error)
        return Response(body, status_code=status, media_type=adapter.JSON_CONTENT_TYPE)
    # Not an answer to the request: what Litestar says of any unhandled exception.
    return Response(
        {"status_code": _SERVER_ERROR, "detail": _INTERNAL_SERVER_ERROR},
        status_code=_SERVER_ERROR,
    )


async def _abandon(error: Exception, scope: Any) -> None:
    if isinstance(error, FartherShoreError) and adapter.answers(error):
        return
    if isinstance(error, HTTPException) and error.status_code < _SERVER_ERROR:
        return
    abandon(scope)


def requires(permission: str) -> Callable[[ASGIConnection[Any, Any, Any, Any], Any], None]:
    """Return a guard that requires a caller holding ``permission``.

    A request with no caller is answered with 401 ``principal_required``; a
    caller without the permission with 403 ``permission_denied``.
    """

    def guard(connection: ASGIConnection[Any, Any, Any, Any], handler: Any) -> None:  # noqa: ARG001
        require_principal(get_context(connection), permission=permission)

    return guard
