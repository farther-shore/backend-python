"""Permission checks for use inside a handler.

The gateway has already enforced a route's required permission before the
request reaches the backend. These helpers are for finer checks, such as
field-level or record-level rules. Checks on a context fail closed: a request
with no permission set holds no permission, whether or not it carries a caller.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from ._claims import Subject, SubjectKind, Via
from ._errors import Code, FartherShoreError
from ._values import Value

if TYPE_CHECKING:
    from ._context import Context

_WILDCARD = "*"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods :func:`route_permission` treats as reads."""


def permission_satisfies(required: str, granted: Iterable[str]) -> bool:
    """Return whether the granted permissions satisfy the required one.

    A permission is satisfied by the global ``"*"`` grant, by the exact key,
    or by ``"<subject>:*"``. A required ``"<subject>:*"`` is satisfied by any
    grant on that subject.

    This is the pure rule. Use :func:`has_permission` to check a request: it
    also denies a request that has no permission set at all.
    """
    if isinstance(granted, (str, bytes)):
        raise TypeError("granted must be a collection of permissions, not one string")
    grants = granted if isinstance(granted, (tuple, list, set, frozenset)) else tuple(granted)
    if _WILDCARD in grants or required in grants:
        return True
    index = required.find(":")
    if index <= 0 or index >= len(required) - 1:
        return False
    subject = required[:index]
    # A literal "*" subject never takes the subject-wildcard rule: only the
    # bare "*" grant is global.
    if subject == _WILDCARD:
        return False
    if f"{subject}:{_WILDCARD}" in grants:
        return True
    if required[index + 1 :] == _WILDCARD:
        prefix = subject + ":"
        return any(permission.startswith(prefix) for permission in grants)
    return False


def route_permission(subject: str, method: str) -> str:
    """Return the conventional permission for a subject and an HTTP method.

    ``"<subject>:read"`` for GET, HEAD and OPTIONS, and ``"<subject>:write"``
    for everything else.
    """
    return f"{subject}:read" if method.upper() in READ_METHODS else f"{subject}:write"


def has_permission(context: Context | None, key: str) -> bool:
    """Return whether the caller of a verified request holds a permission.

    ``None``, or a context with no permission set, holds none.
    """
    if context is None or context.permissions is None:
        return False
    if permission_satisfies(key, context.permissions):
        return True
    return permission_satisfies(key, context.unassigned_product_permissions or ())


def require_permission(context: Context | None, key: str) -> None:
    """Raise ``permission_denied`` (403) unless the caller holds the permission."""
    if not has_permission(context, key):
        raise FartherShoreError(
            Code.PERMISSION_DENIED,
            f"missing required permission: {key}",
            status=403,
            required_permission=key,
        )


def require_principal(context: Context | None, *, permission: str | None = None) -> Context:
    """Assert that a request was verified and carries a caller.

    Returns the context. After it succeeds, ``context.principal`` is not
    ``None``.

    Raises:
        FartherShoreError: ``context_unverified`` (401) when ``context`` is
            ``None``, which means the middleware is not mounted before the
            handler; ``principal_required`` (401) when the request is verified
            but has no caller; ``permission_denied`` (403) when the caller
            lacks ``permission``.
    """
    if context is None:
        raise FartherShoreError(
            Code.CONTEXT_UNVERIFIED,
            "no verified context on this request: the verifying middleware is not "
            "mounted before this handler",
            status=401,
        )
    if context.principal is None:
        raise FartherShoreError(
            Code.PRINCIPAL_REQUIRED,
            "the request is verified but carries no caller identity",
            status=401,
        )
    if context.signed_context is None:
        raise FartherShoreError(
            Code.CONTEXT_UNVERIFIED,
            "the request carries a principal without its signed source claims",
            status=401,
        )
    if permission:
        require_permission(context, permission)
    return context


def require_member(context: Context | None) -> Subject:
    """Assert that the caller is a member and return the subject.

    A member is a person signed in or using a personal API key.

    Raises:
        FartherShoreError: ``member_subject_required`` (403) for a service
            account or a request with no caller.
    """
    if (
        context is None
        or context.principal is None
        or context.principal.subject.kind is not SubjectKind.MEMBER
    ):
        raise FartherShoreError(
            Code.MEMBER_SUBJECT_REQUIRED,
            "this operation requires a member subject (a user session or a personal key)",
            status=403,
        )
    return context.principal.subject


def require_service(context: Context | None) -> Subject:
    """Assert that the caller is a service account and return the subject.

    Raises:
        FartherShoreError: ``service_subject_required`` (403) for a member or
            a request with no caller.
    """
    if (
        context is None
        or context.principal is None
        or context.principal.subject.kind is not SubjectKind.SERVICE
    ):
        raise FartherShoreError(
            Code.SERVICE_SUBJECT_REQUIRED,
            "this operation requires a service subject (an org-owned service-account key)",
            status=403,
        )
    return context.principal.subject


class CredentialKind(Value):
    """How a caller authenticated."""

    PORTAL_SESSION = "portal_session"
    """A member signed in to the portal."""
    API_KEY = "api_key"
    """A member's personal key, or any service account key."""


def credential_kind(context: Context | None) -> CredentialKind | None:
    """Return how the caller authenticated, or ``None`` when there is no caller."""
    if context is None or context.principal is None:
        return None
    subject = context.principal.subject
    if subject.kind is SubjectKind.MEMBER and subject.via is Via.SESSION:
        return CredentialKind.PORTAL_SESSION
    return CredentialKind.API_KEY


def is_portal_session(context: Context | None) -> bool:
    """Return whether the caller is a member signed in to the portal."""
    return credential_kind(context) is CredentialKind.PORTAL_SESSION
