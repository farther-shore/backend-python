"""FastAPI integration.

Add the middleware, then ask for the caller with a dependency::

    from typing import Annotated

    from fastapi import Depends, FastAPI
    from farthershore_backend import CallerContext, Client
    from farthershore_backend.fastapi import Caller, FartherShoreMiddleware, requires

    fs = Client()
    app = FastAPI()
    app.add_middleware(FartherShoreMiddleware, client=fs)

    @app.get("/v1/widgets")
    async def list_widgets(caller: Caller) -> dict[str, str]:
        return {"org": caller.principal.org_id}

    @app.post("/v1/widgets")
    async def create_widget(
        caller: Annotated[CallerContext, Depends(requires("widgets:write"))],
    ) -> None: ...

Starlette apps use the same middleware with
:func:`farthershore_backend.asgi.get_context`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends
from starlette.requests import HTTPConnection

from . import CallerContext, Context, require_principal
from .asgi import FartherShoreMiddleware, get_context, routes

__all__ = [
    "Caller",
    "FartherShoreMiddleware",
    "Verified",
    "get_context",
    "requires",
    "routes",
]


def requires(permission: str) -> Callable[[HTTPConnection], Awaitable[CallerContext]]:
    """Return a dependency that requires a caller holding ``permission``.

    The dependency resolves to the verified request, as a
    :class:`~farthershore_backend.CallerContext`. A request with no caller is
    answered with 401 ``principal_required``; a caller without the
    permission with 403 ``permission_denied``.
    """

    # A coroutine, so FastAPI runs it on the event loop and not on a worker thread.
    async def dependency(connection: HTTPConnection) -> CallerContext:
        return require_principal(get_context(connection), permission=permission)

    return dependency


async def _caller(connection: HTTPConnection) -> CallerContext:
    return require_principal(get_context(connection))


async def _verified(connection: HTTPConnection) -> Context:
    context = get_context(connection)
    if context is None:
        return require_principal(context)
    return context


Caller = Annotated[CallerContext, Depends(_caller)]
"""The verified request, for a route that needs a caller."""

Verified = Annotated[Context, Depends(_verified)]
"""The verified request, for a route that works with or without a caller."""
