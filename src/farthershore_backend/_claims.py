from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from . import _wire
from ._values import Value


class SubjectKind(Value):
    """Which kind of caller made a request."""

    MEMBER = "member"
    """A person in the customer's organization."""
    SERVICE = "service"
    """An organization-owned service account."""


class Via(Value):
    """How a member authenticated."""

    SESSION = "session"
    """Signed in to the portal."""
    API_KEY = "api_key"
    """With a personal API key."""


_ARRAY_CLAIMS = ("permissions", "roles", "deniedPermissions", "unassignedProductPermissions")
_MISSING: Any = object()


@dataclass(frozen=True)
class Subject:
    """The member or service account that made a request.

    Read :attr:`kind` first. ``member_id`` and ``via`` are set for a member,
    ``service_account_id`` for a service account.

    Attributes:
        kind: :attr:`SubjectKind.MEMBER` or :attr:`SubjectKind.SERVICE`.
        member_id: The member's stable id.
        via: How a member authenticated.
        service_account_id: The service account's stable id.
        key_id: The API key used, when the request was made with one. Always
            set for a service account.
    """

    kind: SubjectKind
    member_id: str | None = None
    via: Via | None = None
    service_account_id: str | None = None
    key_id: str | None = None


@dataclass(frozen=True)
class Principal:
    """The verified caller behind a request.

    Attributes:
        org_id: The customer organization's stable id. It is the same for all
            of that customer's traffic and differs between customers, so it is
            safe to key shared data on.
        subject: The member or service account that made the request.
    """

    org_id: str
    subject: Subject


@dataclass(frozen=True)
class SignedContext:
    """The caller context the gateway attached to a request.

    It is authentic because its hash is part of the request signature.
    ``roles``, ``permissions`` and ``unassigned_product_permissions`` are
    ``None`` when the claim was absent and a tuple, possibly empty, when it
    was present. ``environment_id`` is ``None`` for production.
    """

    sub: str = ""
    client_id: str = ""
    actor_sub: str = ""
    org: str = ""
    business_id: str = ""
    compiled_plan_id: str = ""
    subscription_id: str = ""
    subscriber_id: str = ""
    environment_id: str | None = None
    subject_key: str = ""
    subject_kind: str = ""
    service_account_id: str = ""
    roles: tuple[str, ...] | None = None
    permissions: tuple[str, ...] | None = None
    unassigned_product_permissions: tuple[str, ...] | None = None
    claims: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    _has_environment_id: bool = field(default=False, repr=False, compare=False)

    def _environment_matches(self, environment_id: str | None) -> bool:
        # A context with no environment claim matches nothing, not production.
        return self._has_environment_id and self.environment_id == environment_id


def _string_array(claims: Mapping[str, Any], key: str) -> tuple[tuple[str, ...] | None, bool]:
    """Read an optional claim that must be a list of non-blank strings."""
    value = claims.get(key, _MISSING)
    if value is _MISSING:
        return None, True
    if not isinstance(value, list):
        return None, False
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None, False
    return tuple(value), True


def _non_blank(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def decode_context(header: str) -> SignedContext | None:
    """Decode the caller claims carried by an ``x-fs-context`` header value.

    The header is base64url JSON, not a signed token. Only trust the result
    for a request that passed verification, which is how
    :attr:`Context.principal` is produced. Returns ``None`` when the value is
    malformed or is not claim format version 2.
    """
    claims = _wire.decode_context(header)
    if claims is None:
        return None
    version = claims.get("cv")
    if isinstance(version, bool) or not isinstance(version, (int, float)) or version != 2:
        return None

    def text(key: str) -> str:
        value = claims.get(key)
        return value if isinstance(value, str) else ""

    act = claims.get("act")
    actor_sub = act.get("sub") if isinstance(act, dict) else None
    environment = claims.get("environmentId", _MISSING)
    has_environment = environment is None or isinstance(environment, str)
    return SignedContext(
        sub=text("sub"),
        client_id=text("client_id"),
        actor_sub=actor_sub if isinstance(actor_sub, str) else "",
        org=text("org"),
        business_id=text("businessId"),
        compiled_plan_id=text("compiledPlanId"),
        subscription_id=text("subscriptionId"),
        subscriber_id=text("subscriberId"),
        environment_id=environment if isinstance(environment, str) else None,
        subject_key=text("subjectKey"),
        subject_kind=text("subjectKind"),
        service_account_id=text("serviceAccountId"),
        roles=_string_array(claims, "roles")[0],
        permissions=_string_array(claims, "permissions")[0],
        unassigned_product_permissions=_string_array(claims, "unassignedProductPermissions")[0],
        claims=MappingProxyType(claims),
        _has_environment_id=has_environment,
    )


def _well_formed(claims: Mapping[str, Any]) -> bool:
    """Check the claims an identity is built from are present and consistent."""
    if (
        _non_blank(claims.get("sub")) is None
        or _non_blank(claims.get("org")) is None
        or _non_blank(claims.get("businessId")) is None
        or claims.get("subjectKind") not in ("member", "service")
        or not all(_string_array(claims, key)[1] for key in _ARRAY_CLAIMS)
    ):
        return False
    if "unassignedPermissionDecision" in claims and claims["unassignedPermissionDecision"] not in (
        "allow",
        "deny",
    ):
        return False
    # client_id and act.sub both name the credential: they must agree.
    named_by_client = _non_blank(claims.get("client_id"))
    named_by_actor = _non_blank(_actor_sub(claims))
    return not (named_by_client and named_by_actor and named_by_client != named_by_actor)


def _actor_sub(claims: Mapping[str, Any]) -> Any:
    act = claims.get("act")
    return act.get("sub") if isinstance(act, dict) else None


def _service_subject(claims: Mapping[str, Any], sub: str) -> Subject | None:
    explicit = claims.get("serviceAccountId")
    if explicit is not None and _non_blank(explicit) != sub:
        return None
    key_source = claims.get("sub")
    if claims.get("client_id") is not None:
        key_source = claims["client_id"]
    elif _actor_sub(claims) is not None:
        key_source = _actor_sub(claims)
    key_id = _non_blank(key_source)
    if key_id is None:
        return None
    return Subject(kind=SubjectKind.SERVICE, service_account_id=sub, key_id=key_id)


def _member_subject(claims: Mapping[str, Any], sub: str) -> Subject | None:
    if claims.get("act") is None:
        return Subject(kind=SubjectKind.MEMBER, member_id=sub, via=Via.SESSION)
    # Anything that is not an object with a "sub" is refused like one without.
    key_id = _non_blank(_actor_sub(claims))
    if key_id is None:
        return None
    return Subject(kind=SubjectKind.MEMBER, member_id=sub, via=Via.API_KEY, key_id=key_id)


def principal_from_context(context: SignedContext | None) -> Principal | None:
    """Build the caller identity from verified context claims.

    Returns ``None``, never a partial identity, when any identity field is
    missing, malformed or contradictory. Verification treats that as tampering
    and refuses the request.
    """
    if context is None or not context.claims or not _well_formed(context.claims):
        return None
    claims = context.claims
    sub, org = _non_blank(claims["sub"]), _non_blank(claims["org"])
    assert sub is not None and org is not None
    build = _service_subject if claims["subjectKind"] == SubjectKind.SERVICE else _member_subject
    subject = build(claims, sub)
    return None if subject is None else Principal(org_id=org, subject=subject)
