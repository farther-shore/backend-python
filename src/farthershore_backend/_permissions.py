"""Permission checks for use inside a handler.

The gateway has already enforced a route's required permission before the
request reaches the backend. These helpers are for finer checks, such as
field-level or record-level rules. Checks on a context fail closed: a request
with no permission set holds no permission, whether or not it carries a caller.
"""

from __future__ import annotations

from collections.abc import Iterable

from . import _names
from ._claims import Subject
from ._context import CallerContext, Context
from ._errors import FartherShoreError
from ._vocabulary import CredentialKind, ErrorCode, MemberVia, SubjectKind

_WILDCARD = "*"
READ_METHODS = frozenset({_names.METHOD_GET, _names.METHOD_HEAD, _names.METHOD_OPTIONS})
"""The methods :func:`route_permission` treats as reads."""


def permission_satisfies(required: str, granted: Iterable[str]) -> bool:
    """Return whether the granted permissions satisfy the required one.

    A permission is satisfied by the global ``"*"`` grant, by the exact key,
    or by ``"<subject>:*"``. A required ``"<subject>:*"`` is satisfied by any
    valid grant on that subject. Malformed requirements are denied and
    malformed grants are ignored.

    This is the pure rule. Use :func:`has_permission` to check a request: it
    also denies a request that has no permission set at all.
    """
    if isinstance(granted, (str, bytes)):
        raise TypeError("granted must be a collection of permissions, not one string")
    if not isinstance(required, str):
        return False
    required_parts = _permission_parts(required)
    if required != _WILDCARD and required_parts is None:
        return False
    for grant in granted:
        if not isinstance(grant, str):
            continue
        if grant == _WILDCARD:
            return True
        grant_parts = _permission_parts(grant)
        if required_parts is not None and grant_parts is not None:
            subject, verb = required_parts
            grant_subject, grant_verb = grant_parts
            if subject == grant_subject and (verb == _WILDCARD or grant_verb in (_WILDCARD, verb)):
                return True
    return False


def _permission_parts(token: str) -> tuple[str, str] | None:
    subject, separator, verb = token.partition(":")
    if not separator or not subject or subject == _WILDCARD or not verb:
        return None
    return subject, verb


def route_permission(subject: str, method: str) -> str:
    """Return the conventional permission for a subject and an HTTP method.

    ``"<subject>:read"`` for GET, HEAD and OPTIONS, and ``"<subject>:write"``
    for everything else.
    """
    if method.upper() in READ_METHODS:
        return f"{subject}:read"
    return f"{subject}:write"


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
            ErrorCode.PERMISSION_DENIED,
            f"missing required permission: {key}",
            required_permission=key,
        )


def require_principal(context: Context | None, *, permission: str | None = None) -> CallerContext:
    """Return the verified request, refusing one without a caller.

    Every framework integration uses this one function. The result is the
    same context, typed so that ``principal`` and ``signed_context`` are
    never ``None``.

    Args:
        context: The verified request, from the integration's
            ``get_context``.
        permission: A permission the caller must also hold.

    Raises:
        FartherShoreError: ``context_unverified`` (401) when ``context`` is
            ``None``, which means the middleware is not mounted before the
            handler; ``principal_required`` (401) when the request is verified
            but has no caller; ``permission_denied`` (403) when the caller
            lacks ``permission``.
    """
    if context is None:
        raise FartherShoreError(
            ErrorCode.CONTEXT_UNVERIFIED,
            "no verified context on this request: the verifying middleware is not "
            "mounted before this handler",
        )
    if not isinstance(context, CallerContext):
        raise FartherShoreError(
            ErrorCode.PRINCIPAL_REQUIRED,
            "the request is verified but carries no caller identity",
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
            ErrorCode.MEMBER_SUBJECT_REQUIRED,
            "this operation requires a member subject (a user session or a personal key)",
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
            ErrorCode.SERVICE_SUBJECT_REQUIRED,
            "this operation requires a service subject (an org-owned service-account key)",
        )
    return context.principal.subject


def credential_kind(context: Context | None) -> CredentialKind | None:
    """Return how the caller authenticated, or ``None`` when there is no caller."""
    if context is None or context.principal is None:
        return None
    subject = context.principal.subject
    if subject.kind is SubjectKind.MEMBER and subject.via is MemberVia.SESSION:
        return CredentialKind.PORTAL_SESSION
    return CredentialKind.API_KEY


def is_portal_session(context: Context | None) -> bool:
    """Return whether the caller is a member signed in to the portal."""
    return credential_kind(context) is CredentialKind.PORTAL_SESSION
