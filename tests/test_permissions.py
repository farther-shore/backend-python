from __future__ import annotations

import pytest

from conftest import CALLER, Platform, load
from farthershore_backend import (
    Client,
    ErrorCode,
    FartherShoreError,
    credential_kind,
    has_permission,
    permission_satisfies,
    require_member,
    require_permission,
    require_principal,
    require_service,
    route_permission,
)
from farthershore_backend.testing import member, service

VECTORS = load("permission-vectors.json")


def test_vector_counts() -> None:
    assert len(VECTORS["permissionSatisfies"]) == 1266
    assert len(VECTORS["routePermission"]) == 121


def test_permission_satisfies_vectors() -> None:
    failures = [
        case
        for case in VECTORS["permissionSatisfies"]
        if permission_satisfies(case["required"], case["granted"]) is not case["expected"]
    ]
    assert failures == []


def test_route_permission_vectors() -> None:
    failures = [
        case
        for case in VECTORS["routePermission"]
        if route_permission(case["subject"], case["method"]) != case["expected"]
    ]
    assert failures == []


def test_permission_satisfies_accepts_any_iterable() -> None:
    assert permission_satisfies("a:read", iter(["a:*"]))
    assert not permission_satisfies("a:read", iter([]))


def test_one_string_is_not_a_set_of_grants() -> None:
    """Its characters would be read as grants, and "*" grants everything."""
    with pytest.raises(TypeError):
        permission_satisfies("admin:write", "widgets:*")  # type: ignore[arg-type]


def test_checks_fail_closed_without_a_context() -> None:
    assert has_permission(None, "a:read") is False
    with pytest.raises(FartherShoreError) as refused:
        require_permission(None, "a:read")
    assert (refused.value.code, refused.value.status) == (ErrorCode.PERMISSION_DENIED, 403)
    assert refused.value.required_permission == "a:read"
    assert refused.value.to_response() == (403, {"error": ErrorCode.PERMISSION_DENIED})
    with pytest.raises(FartherShoreError) as unverified:
        require_principal(None)
    assert (unverified.value.code, unverified.value.status) == (ErrorCode.CONTEXT_UNVERIFIED, 401)
    assert credential_kind(None) is None


def test_a_request_without_a_permission_set_holds_none(
    platform: Platform, client: Client, clock
) -> None:
    no_caller = client.verify_request(platform.request(clock=clock))
    assert no_caller.permissions is None
    assert has_permission(no_caller, "*") is False
    with pytest.raises(FartherShoreError) as refused:
        require_principal(no_caller)
    assert (refused.value.code, refused.value.status) == (ErrorCode.PRINCIPAL_REQUIRED, 401)


def test_require_principal_and_permission(platform: Platform, client: Client, clock) -> None:
    context = client.verify_request(platform.request(caller=CALLER, clock=clock))
    assert require_principal(context) is context
    assert require_principal(context, permission="reports:read") is context
    assert has_permission(context, "reports:read")
    assert not has_permission(context, "reports:write")
    with pytest.raises(FartherShoreError) as denied:
        require_principal(context, permission="admin:write")
    assert (denied.value.code, denied.value.status) == (ErrorCode.PERMISSION_DENIED, 403)


def test_unassigned_product_permissions_also_grant(
    platform: Platform, client: Client, clock
) -> None:
    caller = member("org-1", "user-1")
    caller.claims["unassignedProductPermissions"] = ["widgets:read"]  # type: ignore[index]
    context = client.verify_request(platform.request(caller=caller, clock=clock))
    assert context.permissions == ()
    assert has_permission(context, "widgets:read")
    assert not has_permission(context, "widgets:write")


def test_member_and_service_subjects(platform: Platform, client: Client, clock) -> None:
    session = client.verify_request(platform.request(caller=CALLER, clock=clock))
    assert require_member(session).member_id == "user-1"
    assert credential_kind(session) == "portal_session"
    with pytest.raises(FartherShoreError) as wrong:
        require_service(session)
    assert (wrong.value.code, wrong.value.status) == (ErrorCode.SERVICE_SUBJECT_REQUIRED, 403)

    account = client.verify_request(
        platform.request(caller=service("org-1", "sa_1", "key_1"), clock=clock)
    )
    subject = require_service(account)
    assert (subject.service_account_id, subject.key_id) == ("sa_1", "key_1")
    assert credential_kind(account) == "api_key"
    with pytest.raises(FartherShoreError) as wrong:
        require_member(account)
    assert (wrong.value.code, wrong.value.status) == (ErrorCode.MEMBER_SUBJECT_REQUIRED, 403)
    with pytest.raises(FartherShoreError):
        require_member(None)


@pytest.mark.parametrize("token", ["", "reports", ":read", "reports:", "*:read", "*:*"])
def test_malformed_permissions_are_inert(token: str) -> None:
    assert not permission_satisfies(token, ["*", token])
    assert not permission_satisfies("reports:*", [token])


def test_non_string_permissions_are_inert() -> None:
    for token in [None, False, 7, {}, []]:
        assert not permission_satisfies(token, ["*"])  # type: ignore[arg-type]
        assert not permission_satisfies("reports:*", [token])  # type: ignore[list-item]
        assert permission_satisfies(
            "reports:read",
            [token, "reports:read"],  # type: ignore[list-item]
        )


def test_first_colon_separates_the_verb() -> None:
    assert permission_satisfies("reports:*", ["reports:read:detail"])
    assert not permission_satisfies("reports:read:detail", ["reports:read"])
