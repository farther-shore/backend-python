"""Flask integration.

Register the extension, then ask for the caller in a view::

    from flask import Flask
    from farthershore_backend import Client
    from farthershore_backend.flask import FartherShore, require_principal

    app = Flask(__name__)
    FartherShore(app, Client())

    @app.post("/v1/widgets")
    def create_widget():
        fs = require_principal(permission="widgets:write")
        ...
"""

from __future__ import annotations

from flask import Flask, Response, request

from . import Client, Context, FartherShoreError, adapter, wsgi
from . import require_principal as _require_principal

__all__ = ["FartherShore", "get_context", "require_principal", "routes"]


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
        client: The client to verify with. Defaults to ``Client()``, which
            reads ``FS_SECRET_KEY``.
    """

    def __init__(self, app: Flask | None = None, client: Client | None = None) -> None:
        self.client = client
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Flask, client: Client | None = None) -> None:
        """Protect an app. Use this with an application factory."""
        self.client = client or self.client or Client()
        app.wsgi_app = wsgi.FartherShoreMiddleware(  # type: ignore[method-assign]
            app.wsgi_app, self.client
        )
        app.extensions["farthershore"] = self
        app.register_error_handler(FartherShoreError, _refuse)


def _refuse(error: FartherShoreError) -> Response:
    status, body = adapter.refusal(error)
    return Response(body, status=status, content_type=adapter.JSON_CONTENT_TYPE)


def get_context() -> Context | None:
    """Return the verified request being handled, or ``None``."""
    return wsgi.get_context(request.environ)


def require_principal(*, permission: str | None = None) -> Context:
    """Return the verified request being handled, requiring a caller.

    Raises:
        FartherShoreError: The request has no caller, or the caller lacks
            ``permission``. The extension answers it with the right status.
    """
    return _require_principal(get_context(), permission=permission)


def routes(app: Flask) -> list[tuple[str, str]]:
    """List the routes a Flask app serves, for :meth:`Client.ready`."""
    found: list[tuple[str, str]] = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        names = set(rule.methods or ())
        if "GET" in names:
            names.discard("HEAD")
        if getattr(rule, "provide_automatic_options", True) is not False:
            names.discard("OPTIONS")
        path = adapter.route_path(rule.rule, angle_brackets=True)
        found.extend((name, path) for name in sorted(names))
    return found
