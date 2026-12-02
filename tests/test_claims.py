from __future__ import annotations

from typing import Any

import pytest

from farthershore_backend import _wire, decode_context
from farthershore_backend._claims import principal_from_context

BASE: dict[str, Any] = {
    "cv": 2,
    "sub": "mem_1",
    "org": "org_1",
    "businessId": "biz_1",
    "subjectKind": "member",
    "environmentId": None,
}


def principal(**changes: Any):
    claims = {**BASE, **changes}
    claims = {key: value for key, value in claims.items() if value is not ...}
    return principal_from_context(decode_context(_wire.encode_context(claims)))


def test_decode_refuses_other_claim_versions() -> None:
    for version in (1, 3, "2", True, None, [2]):
        assert decode_context(_wire.encode_context({**BASE, "cv": version})) is None
    assert decode_context(_wire.encode_context({**BASE, "cv": 2.0})) is not None
    assert decode_context("garbage") is None


def test_decode_reads_the_claims() -> None:
    context = decode_context(
        _wire.encode_context(
            {
                **BASE,
                "client_id": "key_1",
                "act": {"sub": "key_1"},
                "compiledPlanId": "plan_1",
                "subscriptionId": "sub_1",
                "subscriberId": "org_1",
                "environmentId": "env_1",
                "roles": ["admin"],
                "permissions": [],
            }
        )
    )
    assert context is not None
    assert (context.sub, context.org, context.business_id) == ("mem_1", "org_1", "biz_1")
    assert (context.client_id, context.actor_sub) == ("key_1", "key_1")
    assert (context.compiled_plan_id, context.subscription_id) == ("plan_1", "sub_1")
    assert context.environment_id == "env_1"
    assert context.roles == ("admin",)
    assert context.permissions == ()
    assert context.unassigned_product_permissions is None
    assert context.claims["cv"] == 2


def test_environment_claim_must_be_present_to_match() -> None:
    production = decode_context(_wire.encode_context(BASE))
    preview = decode_context(_wire.encode_context({**BASE, "environmentId": "env_1"}))
    absent = decode_context(
        _wire.encode_context({k: v for k, v in BASE.items() if k != "environmentId"})
    )
    numeric = decode_context(_wire.encode_context({**BASE, "environmentId": 7}))
    assert production is not None and preview is not None
    assert absent is not None and numeric is not None
    assert production._environment_matches(None)
    assert not production._environment_matches("env_1")
    assert preview._environment_matches("env_1")
    assert not preview._environment_matches(None)
    assert not preview._environment_matches("env_2")
    assert not absent._environment_matches(None)
    assert not numeric._environment_matches(None)


def test_member_session() -> None:
    found = principal()
    assert found is not None
    assert found.org_id == "org_1"
    assert (found.subject.kind, found.subject.member_id, found.subject.via) == (
        "member",
        "mem_1",
        "session",
    )
    assert found.subject.key_id is None


def test_member_api_key() -> None:
    found = principal(act={"sub": " key_1 "})
    assert found is not None
    assert (found.subject.via, found.subject.key_id) == ("api_key", "key_1")


def test_service_account() -> None:
    for extra, key_id in (
        ({"client_id": "key_1"}, "key_1"),
        ({"act": {"sub": "key_2"}}, "key_2"),
        ({}, "sa_1"),
        ({"serviceAccountId": "sa_1", "client_id": "key_3"}, "key_3"),
    ):
        found = principal(sub="sa_1", subjectKind="service", **extra)
        assert found is not None, extra
        assert found.subject.kind == "service"
        assert (found.subject.service_account_id, found.subject.key_id) == ("sa_1", key_id)
        assert found.subject.member_id is None


@pytest.mark.parametrize(
    "changes",
    [
        {"sub": ""},
        {"sub": "   "},
        {"sub": 7},
        {"sub": ...},
        {"org": ""},
        {"org": ...},
        {"businessId": " "},
        {"subjectKind": "robot"},
        {"subjectKind": ...},
        {"subjectKind": ["member"]},
        {"subjectKind": {"kind": "member"}},
        {"permissions": "reports:read"},
        {"permissions": [""]},
        {"permissions": [7]},
        {"permissions": None},
        {"roles": [" "]},
        {"deniedPermissions": {}},
        {"unassignedProductPermissions": [None]},
        {"unassignedPermissionDecision": "maybe"},
        {"unassignedPermissionDecision": None},
        {"client_id": "key_1", "act": {"sub": "key_2"}},
        {"act": {}},
        {"act": []},
        {"act": "key_1"},
        {"act": {"sub": " "}},
        {"subjectKind": "service", "serviceAccountId": "other"},
        {"subjectKind": "service", "serviceAccountId": ""},
        {"subjectKind": "service", "client_id": ""},
        {"subjectKind": "service", "client_id": 7},
    ],
    ids=str,
)
def test_tampered_identity_is_refused_whole(changes: dict[str, Any]) -> None:
    assert principal(**changes) is None


def test_null_optional_claims_are_treated_as_absent() -> None:
    assert principal(client_id=None, act=None) is not None
    assert principal(subjectKind="service", serviceAccountId=None) is not None
    assert principal(unassignedPermissionDecision="allow") is not None


def test_no_context_is_no_principal() -> None:
    assert principal_from_context(None) is None
