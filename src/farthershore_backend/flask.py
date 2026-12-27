"""Flask integration.

Register the extension, then ask for the caller in a view::

    from flask import Flask
    from farthershore_backend import Client, require_principal
    from farthershore_backend.flask import FartherShore, get_context

    fs = Client()
    app = Flask(__name__)
    FartherShore(app, client=fs)

    @app.post("/v1/widgets")
    def create_widget():
        caller = require_principal(get_context(), permission="widgets:write")
        ...
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any, TypeVar

from flask import Flask, Response, got_request_exception, request

from . import Client, Context, FartherShoreError, adapter, require_principal, wsgi

__all__ = ["FartherShore", "get_context", "requires", "routes"]

_View = TypeVar("_View", bound=Callable[..., Any])

_GET = "GET"
_HEAD = "HEAD"
_OPTIONS = "OPTIONS"
_STATIC = "static"


class FartherShore:
    """The Flask extension. Verifies every request the app receives.

    It wraps the app's WSGI entry point with
    :class:`farthershore_backend.wsgi.FartherShoreMiddleware`, so
    verification runs before Flask reads the request, and registers an error
    handler that answers a :class:`~farthershore_backend.FartherShoreError`
    raised in a view with its status and ``{"error": "<code>"}``. Usage a view
    reported before it failed with any other exception is dropped, as it is
    in every adapter: the caller got a 500, not a result.

    Args:
        app: The app to protect. Omit it and call :meth:`init_app` later when
            using an application factory.
        client: The client to verify with.
    """

    def __init__(self, app: Flask | None = None, *, client: Client) -> None:
        self.client = client
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Flask) -> None:
        """Protect an app. Use this with an application factory."""
        app.wsgi_app = wsgi.FartherShoreMiddleware(  # type: ignore[method-assign]
            app.wsgi_app, self.client
        )
        app.extensions[adapter.CONTEXT_KEY] = self
        app.register_error_handler(FartherShoreError, _refuse)
        got_request_exception.connect(_abandon, app)


def _abandon(sender: Any, **extra: Any) -> None:  # noqa: ARG001
    # Flask is about to answer an unhandled exception with a 500 of its own.
    wsgi.abandon(request.environ)


def _refuse(error: FartherShoreError) -> Response:
    if not adapter.answers(error):
        # Not an answer to the request: Flask handles it like any exception.
        raise error
    status, body = adapter.refusal(error)
    return Response(body, status=status, content_type=adapter.JSON_CONTENT_TYPE)


def get_context() -> Context | None:
    """Return the verified request being handled, or ``None``.

    Pass it to :func:`farthershore_backend.require_principal` to require a
    caller.
    """
    return wsgi.get_context(request.environ)


def requires(permission: str) -> Callable[[_View], _View]:
    """Return a decorator for a view that requires a caller holding ``permission``.

    A request with no caller is answered with 401 ``principal_required``; a
    caller without the permission with 403 ``permission_denied``. Put it under
    the route decorator::

        @app.post("/v1/widgets")
        @requires("widgets:write")
        def create_widget(): ...
    """

    def decorate(view: _View) -> _View:
        if inspect.iscoroutinefunction(view):

            @functools.wraps(view)
            async def guarded_async(*args: Any, **kwargs: Any) -> Any:
                require_principal(get_context(), permission=permission)
                return await view(*args, **kwargs)

            return guarded_async  # type: ignore[return-value]

        @functools.wraps(view)
        def guarded(*args: Any, **kwargs: Any) -> Any:
            require_principal(get_context(), permission=permission)
            return view(*args, **kwargs)

        return guarded  # type: ignore[return-value]

    return decorate


def routes(app: Flask) -> list[tuple[str, str]]:
    """List the routes a Flask app serves, for :meth:`Client.ready`."""
    found: list[tuple[str, str]] = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == _STATIC:
            continue
        names = set(rule.methods or ())
        if _GET in names:
            names.discard(_HEAD)
        if getattr(rule, "provide_automatic_options", True) is not False:
            names.discard(_OPTIONS)
        path = adapter.route_path(rule.rule, angle_brackets=True)
        found.extend((name, path) for name in sorted(names))
    return found
