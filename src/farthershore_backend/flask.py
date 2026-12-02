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

from flask import Flask, Response, request

from . import Client, Context, FartherShoreError, adapter, wsgi

__all__ = ["FartherShore", "get_context", "routes"]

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
    raised in a view with its status and ``{"error": "<code>"}``.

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
