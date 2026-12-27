"""Django REST Framework integration.

The Django middleware verifies every request before a view runs, so list it
in ``MIDDLEWARE`` as for any Django project. These classes are the Django
REST Framework names for what it verified::

    from rest_framework.response import Response
    from rest_framework.views import APIView
    from farthershore_backend.drf import FartherShoreAuthentication, requires

    class Widgets(APIView):
        authentication_classes = (FartherShoreAuthentication,)
        permission_classes = (requires("widgets:write"),)

        def post(self, request):
            return Response({"org": request.auth.principal.org_id})

``request.auth`` is the verified :class:`~farthershore_backend.Context` and
``request.user`` stands for its caller. Both are ``None`` and anonymous for a
request with no caller.
"""

from __future__ import annotations

from typing import Any

from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import BasePermission

from . import Context, Principal, require_principal
from .django import get_context

__all__ = ["CallerUser", "FartherShoreAuthentication", "get_context", "requires"]

# Names the scheme when Django REST Framework itself answers 401.
_CHALLENGE = "FartherShore"


class CallerUser:
    """What ``request.user`` is for a request with a verified caller.

    It is not a Django user: the caller is your customer's member or service
    account, known to the platform and not to your database.

    Attributes:
        principal: The verified caller.
    """

    is_authenticated = True
    is_anonymous = False
    is_active = True

    def __init__(self, principal: Principal) -> None:
        self.principal = principal


class FartherShoreAuthentication(BaseAuthentication):  # type: ignore[misc]
    """Sets ``request.user`` and ``request.auth`` from the verified request.

    It verifies nothing itself: the Django middleware has already refused any
    request the gateway did not sign.
    """

    def authenticate(self, request: Any) -> tuple[CallerUser, Context] | None:
        """Return the caller and the verified request, or ``None`` with no caller."""
        context = get_context(request)
        if context is None or context.principal is None:
            return None
        return CallerUser(context.principal), context

    def authenticate_header(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        request: Any,  # noqa: ARG002
    ) -> str:
        """Make a refusal of an anonymous request a 401 rather than a 403."""
        return _CHALLENGE


def requires(permission: str | None = None) -> type[BasePermission]:
    """Return a permission class that requires a caller, holding ``permission`` if given.

    A request with no caller is answered with 401 ``principal_required``; a
    caller without the permission with 403 ``permission_denied``. The body is
    ``{"error": "<code>"}``, as everywhere else, because the Django middleware
    answers it.
    """

    class Requires(BasePermission):  # type: ignore[misc]
        def has_permission(  # pyright: ignore[reportIncompatibleMethodOverride]
            self,
            request: Any,
            view: Any,  # noqa: ARG002
        ) -> bool:
            require_principal(get_context(request), permission=permission)
            return True

    return Requires
