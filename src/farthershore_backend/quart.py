"""Quart integration.

Register the extension, then ask for the caller in a view::

    from quart import Quart
    from farthershore_backend import Client, require_principal
    from farthershore_backend.quart import FartherShore, get_context

    fs = Client()
    app = Quart(__name__)
    FartherShore(app, client=fs)

    @app.post("/v1/widgets")
    async def create_widget():
        caller = require_principal(get_context(), permission="widgets:write")
        ...
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from quart import Quart, Response, got_request_exception, request

from . import Client, Context, FartherShoreError, adapter, asgi, require_principal

__all__ = ["FartherShore", "get_context", "requires"]

_View = TypeVar("_View", bound=Callable[..., Awaitable[Any]])


class FartherShore:
    """The Quart extension. Verifies every request the app receives.

    It wraps the app's ASGI entry point with
    :class:`farthershore_backend.asgi.FartherShoreMiddleware`, so
    verification runs before Quart reads the request, and registers an error
    handler that answers a :class:`~farthershore_backend.FartherShoreError`
    raised in a view with its status and ``{"error": "<code>"}``. Usage a view
    reported before it failed with any other exception is dropped, as it is
    in every adapter: the caller got a 500, not a result.

    Args:
        app: The app to protect. Omit it and call :meth:`init_app` later when
            using an application factory.
        client: The client to verify with.
    """

    def __init__(self, app: Quart | None = None, *, client: Client) -> None:
        self.client = client
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Quart) -> None:
        """Protect an app. Use this with an application factory."""
        # Quart types its entry point with its server's own ASGI names.
        entry: Any = app.asgi_app
        protected: Any = asgi.FartherShoreMiddleware(entry, self.client)
        app.asgi_app = protected  # type: ignore[method-assign]
        app.extensions[adapter.CONTEXT_KEY] = self
        app.register_error_handler(FartherShoreError, _refuse)
        got_request_exception.connect(_abandon, app)


def _abandon(sender: Any, **extra: Any) -> None:  # noqa: ARG001
    # Quart is about to answer an unhandled exception with a 500 of its own.
    asgi.abandon(request.scope)


def _refuse(error: FartherShoreError) -> Response:
    if not adapter.answers(error):
        # Not an answer to the request: Quart handles it like any exception.
        raise error
    status, body = adapter.refusal(error)
    return Response(body, status=status, content_type=adapter.JSON_CONTENT_TYPE)


def get_context() -> Context | None:
    """Return the verified request being handled, or ``None``.

    Pass it to :func:`farthershore_backend.require_principal` to require a
    caller.
    """
    return asgi.get_context(request.scope)


def requires(permission: str) -> Callable[[_View], _View]:
    """Return a decorator for a view that requires a caller holding ``permission``.

    A request with no caller is answered with 401 ``principal_required``; a
    caller without the permission with 403 ``permission_denied``. Put it under
    the route decorator.
    """

    def decorate(view: _View) -> _View:
        @functools.wraps(view)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            require_principal(get_context(), permission=permission)
            return await view(*args, **kwargs)

        return guarded  # type: ignore[return-value]

    return decorate
