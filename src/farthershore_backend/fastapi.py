"""FastAPI integration.

Add the middleware, then ask for the caller with a dependency::

    from typing import Annotated

    from fastapi import Depends, FastAPI
    from farthershore_backend import Client, Context
    from farthershore_backend.fastapi import FartherShoreMiddleware, require_principal

    app = FastAPI()
    app.add_middleware(FartherShoreMiddleware, client=Client())

    @app.post("/v1/widgets")
    def create_widget(fs: Annotated[Context, Depends(require_principal("widgets:write"))]):
        ...

Starlette apps use the same middleware with
:func:`farthershore_backend.asgi.get_context`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends
from starlette.requests import HTTPConnection

from . import Context
from . import require_principal as _require_principal
from .asgi import FartherShoreMiddleware, get_context, routes

__all__ = [
    "Caller",
    "FartherShoreMiddleware",
    "Verified",
    "get_context",
    "require_principal",
    "routes",
]


def require_principal(permission: str | None = None) -> Callable[[HTTPConnection], Context]:
    """Return a dependency that requires a caller, and optionally a permission.

    The dependency resolves to the verified
    :class:`~farthershore_backend.Context`. A request with no caller is
    answered with 401 ``principal_required``; a caller without the
    permission with 403 ``permission_denied``.
    """

    def dependency(connection: HTTPConnection) -> Context:
        return _require_principal(get_context(connection), permission=permission)

    return dependency


def _verified(connection: HTTPConnection) -> Context:
    context = get_context(connection)
    if context is None:
        return _require_principal(context)
    return context


Caller = Annotated[Context, Depends(require_principal())]
"""The verified request, for a route that needs a caller."""

Verified = Annotated[Context, Depends(_verified)]
"""The verified request, for a route that works with or without a caller."""
