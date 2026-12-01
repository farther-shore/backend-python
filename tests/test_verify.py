from __future__ import annotations

from typing import Any

import pytest

from conftest import CALLER, Clock, Platform
from farthershore_backend import (
    MAX_BODY_BYTES,
    Client,
    FartherShoreError,
    MemoryNonceStore,
    Request,
    _wire,
)
from farthershore_backend.testing import Caller, member

PREVIEW = {"id": "env_1", "slug": "preview", "name": "Preview", "kind": "preview", "branch": "dev"}
PRODUCTION = {
    "id": None,
    "slug": "production",
    "name": "production",
    "kind": "production",
    "branch": None,
}


def refused(client: Client, request: Request) -> FartherShoreError:
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request)
    return caught.value


def edit(request: Request, **headers: Any) -> Request:
    merged = {**request.headers}
    for name, value in headers.items():
        key = "x-fs-" + name.replace("_", "-")
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return Request(
        method=request.method,
        path=request.path,
        raw_query=request.raw_query,
        headers=merged,
        body=request.body,
        body_exempt=request.body_exempt,
    )


def test_a_signed_request_verifies(platform: Platform, client: Client, clock: Clock) -> None:
    request = platform.request(
        "POST", "/v1/echo?x=1&y=two", body=b'{"q":1}', caller=CALLER, clock=clock
    )
    context = client.verify_request(request)
    assert context.request_id == request.headers["x-fs-request-id"]
    assert (context.business_id, context.backend_id) == ("biz_test", "be_test")
    assert (context.route_id, context.policy_version) == ("route_test", "pv_1")
    assert context.signed_at.timestamp() == int(clock.now)
    assert context.body_hash == _wire.hash_body(b'{"q":1}')
    assert context.environment.is_production and context.environment.slug == "production"
    assert context.principal is not None and context.principal.org_id == "org-1"
    assert context.permissions == ("reports:read",)
    assert context.signed_context is not None
    assert context.signed_context.subscription_id == "sub_test"


def test_verification_makes_no_network_call_once_warm(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    calls = list(platform.calls)
    assert calls == ["/v1/runtime/bootstrap", "/.well-known/jwks.json"]
    for _ in range(20):
        client.verify_request(platform.request(caller=CALLER, clock=clock))
    assert platform.calls == calls


def test_missing_signature(platform: Platform, client: Client, clock: Clock) -> None:
    error = refused(client, Request(method="POST", path="/v1/echo"))
    assert (error.code, error.status) == ("missing_signature", 401)
    error = refused(client, edit(platform.request(clock=clock), signature=""))
    assert error.code == "missing_signature"


def test_an_unsigned_request_never_reaches_the_keys_or_the_replay_store(
    platform: Platform, client: Client, clock: Clock
) -> None:
    refused(client, Request(method="POST", path="/v1/echo"))
    assert "/.well-known/jwks.json" not in platform.calls


@pytest.mark.parametrize(
    "header",
    [
        "key_id",
        "request_id",
        "timestamp",
        "business_id",
        "backend_id",
        "environment_id",
        "policy_version",
        "body_hash",
    ],
)
def test_malformed_signature_when_a_required_header_is_missing(
    platform: Platform, client: Client, clock: Clock, header: str
) -> None:
    error = refused(client, edit(platform.request(clock=clock), **{header: None}))
    assert (error.code, error.status) == ("malformed_signature", 401)


@pytest.mark.parametrize(
    "header", ["key_id", "request_id", "business_id", "backend_id", "body_hash"]
)
def test_malformed_signature_when_a_required_header_is_empty(
    platform: Platform, client: Client, clock: Clock, header: str
) -> None:
    assert refused(client, edit(platform.request(clock=clock), **{header: ""})).code == (
        "malformed_signature"
    )


@pytest.mark.parametrize("value", ["soon", "1.5", "1_000", " 5", "٣", "9" * 30, ""])
def test_malformed_signature_when_the_timestamp_is_not_an_integer(
    platform: Platform, client: Client, clock: Clock, value: str
) -> None:
    assert refused(client, edit(platform.request(clock=clock), timestamp=value)).code == (
        "malformed_signature"
    )


def test_malformed_signature_when_the_signature_cannot_be_decoded(
    platform: Platform, client: Client, clock: Clock
) -> None:
    assert refused(client, edit(platform.request(clock=clock), signature="not base64!")).code == (
        "malformed_signature"
    )


def test_bad_signature(platform: Platform, client: Client, clock: Clock) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    assert refused(client, edit(request, signature="A" * 86)).code == "bad_signature"
    assert refused(client, edit(request, signature="AAAA")).code == "bad_signature"
    other = Platform().request(caller=CALLER, clock=clock)
    assert refused(client, other).code == "bad_signature"


@pytest.mark.parametrize(
    "change",
    [
        {"method": "PUT"},
        {"path": "/v1/echo/"},
        {"path": "/v1/Echo"},
        {"raw_query": "x=1&y=2"},
        {"raw_query": ""},
    ],
    ids=str,
)
def test_bad_signature_when_the_request_line_differs(
    platform: Platform, client: Client, clock: Clock, change: dict[str, str]
) -> None:
    request = platform.request("POST", "/v1/echo?x=1", clock=clock)
    changed = Request(
        **{
            "method": request.method,
            "path": request.path,
            "raw_query": request.raw_query,
            "headers": request.headers,
            **change,
        }
    )
    assert refused(client, changed).code == "bad_signature"


@pytest.mark.parametrize(
    "header", ["request_id", "route_id", "policy_version", "context", "environment_id"]
)
def test_bad_signature_when_a_signed_header_differs(
    platform: Platform, client: Client, clock: Clock, header: str
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    forged = _wire.encode_context({"cv": 2, "sub": "attacker", "businessId": "biz_test"})
    value = forged if header == "context" else "changed"
    assert refused(client, edit(request, **{header: value})).code == "bad_signature"


def test_dropping_the_caller_context_breaks_the_signature(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    assert refused(client, edit(request, context=None)).code == "bad_signature"


def test_timestamp_window(platform: Platform, client: Client, clock: Clock) -> None:
    for offset, code in (
        (-300, None),
        (300, None),
        (-301, "clock_skew"),
        (305, "clock_skew"),
        (-306, "expired_signature"),
        (306, "expired_signature"),
        (86_400, "expired_signature"),
    ):
        request = platform.request(at=clock.now + offset)
        if code is None:
            client.verify_request(request)
        else:
            error = refused(client, request)
            assert (error.code, error.status) == (code, 401), offset


def test_body_hash_mismatch(platform: Platform, client: Client, clock: Clock) -> None:
    request = platform.request(body=b'{"q":2}', signed_body=b'{"q":1}', clock=clock)
    error = refused(client, request)
    assert (error.code, error.status) == ("body_hash_mismatch", 401)
    empty = platform.request(body=b"", signed_body=b"x", clock=clock)
    assert refused(client, empty).code == "body_hash_mismatch"


def test_an_exempt_body_is_signed_as_a_marker(
    platform: Platform, client: Client, clock: Clock
) -> None:
    signed = platform.request(content_type="application/octet-stream", clock=clock)
    exempt = Request(
        method=signed.method, path=signed.path, headers=signed.headers, body_exempt=True
    )
    assert client.verify_request(exempt).body_hash == "STREAM"
    again = platform.request(content_type="application/octet-stream", clock=clock)
    assert refused(client, again).code == "body_hash_mismatch"


def test_body_too_large(platform: Platform, client: Client, clock: Clock) -> None:
    body = b"a" * (MAX_BODY_BYTES + 1)
    error = refused(client, platform.request(body=body, clock=clock))
    assert (error.code, error.status) == ("body_too_large", 413)
    assert error.to_response() == (413, {"error": "body_too_large"})


def test_a_body_at_the_ceiling_is_accepted(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(body=b"a" * MAX_BODY_BYTES, clock=clock))


def test_route_mismatch_for_another_business_or_backend(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(clock=clock)
    error = refused(client, edit(request, business_id="biz_other"))
    assert (error.code, error.status) == ("route_mismatch", 401)
    assert refused(client, edit(request, backend_id="be_other")).code == "route_mismatch"


def test_unknown_key_id(platform: Platform, client: Client, clock: Clock) -> None:
    request = edit(platform.request(clock=clock), key_id="other-key")
    error = refused(client, request)
    assert (error.code, error.status) == ("unknown_key_id", 401)


def test_jwks_unavailable_on_a_cold_cache(platform: Platform, client: Client, clock: Clock) -> None:
    platform.fail["/.well-known/jwks.json"] = OSError("connection refused")
    error = refused(client, platform.request(clock=clock))
    assert (error.code, error.status) == ("jwks_unavailable", 401)


def sign_context(platform: Platform, claims: dict[str, Any], clock: Clock, **sign: Any) -> Request:
    caller = Caller(claims)
    request = platform.request(caller=caller, clock=clock, **sign)
    return request


def test_context_unverified(platform: Platform, client: Client, clock: Clock) -> None:
    base = dict(member("org-1", "user-1").claims)
    for claims in (
        {**base, "cv": 1},
        {**base, "subjectKind": "robot"},
        {**base, "sub": ""},
        {**base, "permissions": "all"},
    ):
        error = refused(client, sign_context(platform, claims, clock))
        assert (error.code, error.status) == ("context_unverified", 401), claims


def test_context_minted_for_another_business_is_refused(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    foreign = _wire.encode_context({**CALLER.claims, "businessId": "biz_other"})
    headers = {**request.headers, "x-fs-context": foreign}
    resigned = platform.sign("POST", "/v1/echo", at=clock.now)
    # Sign the foreign context properly so only the business check can refuse it.
    canonical = _wire.canonical_string(
        method="POST",
        path="/v1/echo",
        query="",
        body_hash=_wire.EMPTY_BODY_SHA256,
        request_id=resigned["x-fs-request-id"],
        timestamp=int(clock.now),
        business_id="biz_test",
        backend_id="be_test",
        route_id="route_test",
        policy_version="pv_1",
        context_hash=_wire.hash_body(foreign.encode()),
        environment_id="",
    )
    headers = {
        **resigned,
        "x-fs-context": foreign,
        "x-fs-signature": _wire.sign(canonical, platform._key),
    }
    error = refused(client, Request(method="POST", path="/v1/echo", headers=headers))
    assert error.code == "context_unverified"


def test_environment_mismatch_between_context_and_header(
    platform: Platform, client: Client, clock: Clock
) -> None:
    claims = {**member("org-1", "user-1").claims, "environmentId": "env_1"}
    error = refused(client, sign_context(platform, claims, clock))
    assert (error.code, error.status) == ("environment_mismatch", 401)
    absent = {k: v for k, v in member("org-1", "user-1").claims.items() if k != "environmentId"}
    assert refused(client, sign_context(platform, absent, clock)).code == "environment_mismatch"


def test_environment_mismatch_when_the_key_does_not_serve_production(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["environment"] = {
        "scope": "non-production",
        "accepts": {"production": False, "nonProduction": "all"},
    }
    error = refused(client, platform.request(clock=clock))
    assert (error.code, error.status) == ("environment_mismatch", 401)


def test_a_key_without_an_accepts_list_fails_closed(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["environment"] = {"scope": "env:env_1", "accepts": None}
    assert refused(client, platform.request(clock=clock)).code == "environment_mismatch"


def test_a_key_scoped_to_all_serves_without_an_accepts_list(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["environment"] = {"scope": "all", "accepts": None}
    client.verify_request(platform.request(clock=clock))


def test_environment_unknown_refreshes_once_then_refuses(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["environments"] = [PREVIEW]
    error = refused(client, platform.request(clock=clock))
    assert (error.code, error.status) == ("environment_unknown", 401)
    assert platform.count("/v1/runtime/bootstrap") == 2
    refused(client, platform.request(clock=clock))
    assert platform.count("/v1/runtime/bootstrap") == 2
    platform.overrides["environments"] = [PRODUCTION, PREVIEW]
    clock.advance(31)
    client.verify_request(platform.request(clock=clock))
    assert platform.count("/v1/runtime/bootstrap") == 3


def test_route_unknown_refreshes_once_then_refuses(
    platform: Platform, client: Client, clock: Clock
) -> None:
    error = refused(client, platform.request(route_id="route_new", clock=clock))
    assert (error.code, error.status) == ("route_unknown", 403)
    assert error.to_response() == (403, {"error": "route_unknown", "routeId": "route_new"})
    assert platform.count("/v1/runtime/bootstrap") == 2
    refused(client, platform.request(route_id="route_new", clock=clock))
    assert platform.count("/v1/runtime/bootstrap") == 2


def test_a_newly_released_route_is_served_after_one_refresh(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    platform.overrides["routes"] = [{"id": "route_test"}, {"id": "route_new"}]
    context = client.verify_request(platform.request(route_id="route_new", clock=clock))
    assert context.route_id == "route_new"
    assert platform.count("/v1/runtime/bootstrap") == 2


def test_a_refused_route_can_be_retried_unchanged(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(route_id="route_new", clock=clock)
    assert refused(client, request).code == "route_unknown"
    platform.overrides["routes"] = [{"id": "route_new"}]
    clock.advance(31)
    client.verify_request(request)


def test_a_request_without_a_route_id_is_served(
    platform: Platform, client: Client, clock: Clock
) -> None:
    assert client.verify_request(platform.request(route_id="", clock=clock)).route_id == ""


def test_replayed_nonce(platform: Platform, client: Client, clock: Clock) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    client.verify_request(request)
    error = refused(client, request)
    assert (error.code, error.status) == ("replayed_nonce", 401)
    clock.advance(200)
    assert refused(client, request).code == "replayed_nonce"


def test_an_id_is_remembered_for_as_long_as_its_signature_is_accepted(
    platform: Platform, client: Client, clock: Clock
) -> None:
    """A request signed by a clock running ahead stays valid for almost ten minutes."""
    request = platform.request(caller=CALLER, at=clock.now + 290)
    client.verify_request(request)
    for _ in range(11):
        clock.advance(50)
        assert refused(client, request).code == "replayed_nonce"
    clock.advance(60)
    assert refused(client, request).code == "expired_signature"


def test_a_request_refused_before_the_replay_check_does_not_consume_its_id(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    assert refused(client, edit(request, signature="A" * 86)).code == "bad_signature"
    client.verify_request(request)


class BrokenStore:
    def check_and_remember(self, request_id: str) -> bool:
        raise ConnectionError("store is down")


def test_a_replay_store_that_cannot_answer_refuses_the_request(
    platform: Platform, clock: Clock
) -> None:
    client = platform.client(_now=clock, nonce_store=BrokenStore())
    error = refused(client, platform.request(clock=clock))
    assert error.code == "replayed_nonce"
    assert "unavailable" in error.message


class Recording:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def check_and_remember(self, request_id: str) -> bool:
        self.seen.append(request_id)
        return self.seen.count(request_id) > 1


def test_a_custom_replay_store_is_consulted_only_for_verified_requests(
    platform: Platform, clock: Clock
) -> None:
    store = Recording()
    client = platform.client(_now=clock, nonce_store=store)
    request = platform.request(clock=clock)
    refused(client, edit(request, signature="A" * 86))
    refused(client, Request(method="GET", path="/"))
    assert store.seen == []
    client.verify_request(request)
    assert refused(client, request).code == "replayed_nonce"
    assert store.seen == [request.headers["x-fs-request-id"]] * 2


def test_refusals_come_in_a_fixed_order(platform: Platform, client: Client, clock: Clock) -> None:
    """Each request breaks one more check than the last; the earliest one wins."""
    wrong = Platform()
    request = platform.request(body=b"x", signed_body=b"y", at=clock.now - 400, clock=clock)
    assert refused(client, edit(request, key_id=None)).code == "malformed_signature"
    assert refused(client, edit(request, business_id="biz_other")).code == "expired_signature"
    recent = platform.request(body=b"x", signed_body=b"y", clock=clock)
    assert refused(client, edit(recent, business_id="biz_other")).code == "body_hash_mismatch"
    matching = platform.request(body=b"x", clock=clock)
    assert refused(client, edit(matching, business_id="biz_other", key_id="k")).code == (
        "route_mismatch"
    )
    assert refused(client, edit(matching, key_id="k", signature="A" * 86)).code == "unknown_key_id"
    foreign = wrong.request(body=b"x", route_id="route_new", clock=clock)
    assert refused(client, foreign).code == "bad_signature"
    assert platform.count("/v1/runtime/bootstrap") == 1


def test_client_needs_a_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FS_SECRET_KEY", raising=False)
    with pytest.raises(FartherShoreError) as missing:
        Client()
    assert missing.value.code == "missing_token"
    with pytest.raises(FartherShoreError) as invalid:
        Client("sk_live_nope")
    assert invalid.value.code == "invalid_token"
    monkeypatch.setenv("FS_SECRET_KEY", "fsrt_test_env")
    assert Client()._secret_key == "fsrt_test_env"


def test_an_empty_shared_replay_store_is_used_not_replaced(
    platform: Platform, clock: Clock
) -> None:
    store = MemoryNonceStore()
    first = platform.client(_now=clock, nonce_store=store)
    second = platform.client(_now=clock, nonce_store=store)
    request = platform.request(clock=clock)
    first.verify_request(request)
    assert refused(second, request).code == "replayed_nonce"
