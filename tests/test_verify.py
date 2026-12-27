from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from typing import Any

import pytest

from conftest import CALLER, Clock, Platform
from farthershore_backend import (
    DEFAULT_API_URL,
    MAX_BODY_BYTES,
    PINNED_PLATFORM_ROOTS,
    Client,
    ConfigurationError,
    ErrorCode,
    FartherShoreError,
    IncomingRequest,
    MemoryNonceStore,
    PlatformRoot,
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


def refused(client: Client, request: IncomingRequest) -> FartherShoreError:
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request)
    return caught.value


def refusal(client: Client, request: IncomingRequest) -> tuple[int, dict[str, str]]:
    """Return the status and body a refused request is answered with."""
    status, body = refused(client, request).to_response()
    assert status is not None
    return status, {name: str(value) for name, value in body.items()}


def edit(request: IncomingRequest, **headers: Any) -> IncomingRequest:
    merged = {**request.headers}
    for name, value in headers.items():
        key = "x-fs-" + name.replace("_", "-")
        if name == "signature":
            key += "-v2"
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return IncomingRequest(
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
    assert (context.environment_epoch, context.report_url) == (1, platform.report_url)
    assert context.principal is not None and context.principal.org_id == "org-1"
    assert context.permissions == ("reports:read",)
    assert context.signed_context is not None
    assert context.signed_context.subscription_id == "sub_test"


def test_verification_makes_no_network_call_once_warm(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    calls = list(platform.calls)
    assert calls == ["/v1/runtime/bootstrap"]
    for _ in range(20):
        client.verify_request(platform.request(caller=CALLER, clock=clock))
    assert platform.calls == calls


def test_missing_signature(platform: Platform, client: Client, clock: Clock) -> None:
    error = refused(client, IncomingRequest(method="POST", path="/v1/echo"))
    assert (error.code, error.status) == (ErrorCode.MISSING_SIGNATURE, 401)
    error = refused(client, edit(platform.request(clock=clock), signature=""))
    assert error.code == ErrorCode.MISSING_SIGNATURE


def test_an_unsigned_request_never_reaches_the_platform(
    platform: Platform, client: Client, clock: Clock
) -> None:
    refused(client, IncomingRequest(method="POST", path="/v1/echo"))
    assert platform.calls == []


@pytest.mark.parametrize("version", ["x-fs-signature", "x-fs-signature-v1"])
def test_a_signature_of_the_old_kind_is_no_signature(
    platform: Platform, client: Client, clock: Clock, version: str
) -> None:
    request = platform.request(clock=clock)
    request.headers[version] = request.headers.pop("x-fs-signature-v2")
    assert refusal(client, request) == (401, {"error": "missing_signature"})


@pytest.mark.parametrize(
    "header",
    [
        "certificate",
        "key_ids",
        "environment_epoch",
        "report_url",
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
    assert (error.code, error.status) == (ErrorCode.MALFORMED_SIGNATURE, 401)


@pytest.mark.parametrize(
    "header",
    [
        "certificate",
        "key_ids",
        "environment_epoch",
        "report_url",
        "request_id",
        "business_id",
        "backend_id",
        "body_hash",
    ],
)
def test_malformed_signature_when_a_required_header_is_empty(
    platform: Platform, client: Client, clock: Clock, header: str
) -> None:
    assert refused(client, edit(platform.request(clock=clock), **{header: ""})).code == (
        ErrorCode.MALFORMED_SIGNATURE
    )


NOT_INTEGERS = ["soon", "1.5", "1_000", " 5", "+5", "-5", "05", "5\n", "1e3", "٣", "9" * 30, ""]


@pytest.mark.parametrize("value", NOT_INTEGERS)
@pytest.mark.parametrize("header", ["timestamp", "environment_epoch"])
def test_malformed_signature_when_a_number_is_not_canonical(
    platform: Platform, client: Client, clock: Clock, header: str, value: str
) -> None:
    changed = edit(platform.request(clock=clock), **{header: value})
    assert refused(client, changed).code == ErrorCode.MALFORMED_SIGNATURE
    assert platform.calls == []


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("environment_epoch", "0"),
        ("key_ids", "A" * 64),
        ("key_ids", "0" * 63),
        ("key_ids", "0" * 64 + "\n"),
        ("key_ids", ",".join(["0" * 64] * 2)),
        ("key_ids", f"{'1' * 64},{'0' * 64}"),
        ("key_ids", ",".join(f"{index:064x}" for index in range(17))),
        ("report_url", "http://api.example.test/_fs/usage/reports"),
        ("report_url", "https://user@api.example.test/_fs/usage/reports"),
        ("report_url", "https://api.example.test/\n"),
        ("report_url", "/_fs/usage/reports"),
    ],
)
def test_malformed_signature_when_a_header_has_the_wrong_shape(
    platform: Platform, client: Client, clock: Clock, header: str, value: str
) -> None:
    changed = edit(platform.request(clock=clock), **{header: value})
    assert refusal(client, changed) == (401, {"error": "malformed_signature"})
    assert platform.calls == []


@pytest.mark.parametrize("value", ["\udcff", "é", "\x00", "a\nb", "a\rb", "x" * 100_000, "\ud800"])
def test_a_hostile_header_is_refused_and_never_raises(
    platform: Platform, client: Client, clock: Clock, value: str
) -> None:
    signed = platform.request(caller=CALLER, clock=clock).headers
    for name in signed:
        request = platform.request(caller=CALLER, clock=clock)
        request.headers[name] = value
        status, body = refusal(client, request)
        assert status in (401, 403), name
        assert body["error"] in {code.value for code in ErrorCode}, name


def test_a_signature_that_cannot_be_decoded_is_a_bad_one(
    platform: Platform, client: Client, clock: Clock
) -> None:
    genuine = platform.request(clock=clock).headers["x-fs-signature-v2"]
    for signature in ("not base64!", genuine + "=", genuine + "\n", " " + genuine, "A"):
        changed = edit(platform.request(clock=clock), signature=signature)
        assert refusal(client, changed) == (401, {"error": "bad_signature"})


def test_bad_signature(platform: Platform, client: Client, clock: Clock) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    assert refused(client, edit(request, signature="A" * 86)).code == ErrorCode.BAD_SIGNATURE
    assert refused(client, edit(request, signature="AAAA")).code == ErrorCode.BAD_SIGNATURE
    other = Platform()
    other.secret_key = platform.secret_key
    assert refusal(client, other.request(caller=CALLER, clock=clock)) == (
        401,
        {"error": "bad_signature", "reason": "certificate_invalid"},
    )
    # A genuine certificate vouches only for its own key.
    spliced = other.request(caller=CALLER, clock=clock)
    assert refusal(client, edit(spliced, certificate=request.headers["x-fs-certificate"])) == (
        401,
        {"error": "bad_signature"},
    )


def test_a_certificate_for_webhooks_does_not_sign_requests(
    platform: Platform, client: Client, clock: Clock
) -> None:
    webhook = platform.sign_webhook("webhook.test", {}, at=clock.now)
    changed = edit(platform.request(clock=clock), certificate=webhook.headers["x-fs-certificate"])
    assert refusal(client, changed) == (
        401,
        {"error": "bad_signature", "reason": "certificate_invalid"},
    )


def test_a_certificate_under_an_unknown_root_says_so(platform: Platform, clock: Clock) -> None:
    """A client without the kit's root trusts only the pinned ones."""
    client = platform.client(_now=clock, trusted_roots=PINNED_PLATFORM_ROOTS)
    assert refusal(client, platform.request(clock=clock)) == (
        401,
        {"error": "bad_signature", "reason": "unknown_platform_root"},
    )


def test_an_expired_certificate_says_so(platform: Platform, client: Client, clock: Clock) -> None:
    old = platform.request(at=clock.now - 7 * 86_400).headers["x-fs-certificate"]
    assert refusal(client, edit(platform.request(clock=clock), certificate=old)) == (
        401,
        {"error": "expired_signature", "reason": "certificate_expired"},
    )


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
    changed = IncomingRequest(
        **{
            "method": request.method,
            "path": request.path,
            "raw_query": request.raw_query,
            "headers": request.headers,
            **change,
        }
    )
    assert refused(client, changed).code == ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize(
    "header",
    [
        "request_id",
        "route_id",
        "policy_version",
        "context",
        "environment_id",
        "environment_epoch",
        "report_url",
        "key_ids",
        "timestamp",
        "backend_id",
        "body_hash",
    ],
)
def test_bad_signature_when_a_signed_header_differs(
    platform: Platform, client: Client, clock: Clock, header: str
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    forged = _wire.encode_context({"cv": 2, "sub": "attacker", "businessId": "biz_test"})
    value = {
        "context": forged,
        "environment_epoch": "2",
        "report_url": "https://elsewhere.example/_fs/usage/reports",
        "key_ids": ",".join(sorted((platform.key_id, "0" * 64))),
        "timestamp": str(int(clock.now) + 1),
    }.get(header, "changed")
    assert refused(client, edit(request, **{header: value})).code == ErrorCode.BAD_SIGNATURE


def test_dropping_the_caller_context_breaks_the_signature(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    assert refused(client, edit(request, context=None)).code == ErrorCode.BAD_SIGNATURE


def test_timestamp_window(platform: Platform, client: Client, clock: Clock) -> None:
    for offset in (-65, -60, 0, 5):
        client.verify_request(platform.request(at=clock.now + offset))
    for offset in (-86_400, -300, -66, 6, 300, 86_400):
        fresh = platform.request(clock=clock).headers["x-fs-certificate"]
        # Keep the certificate current, so only the request itself is late.
        late = edit(platform.request(at=clock.now + offset), certificate=fresh)
        assert refusal(client, late) == (401, {"error": "expired_signature"}), offset


def test_body_hash_mismatch(platform: Platform, client: Client, clock: Clock) -> None:
    request = platform.request(body=b'{"q":2}', signed_body=b'{"q":1}', clock=clock)
    error = refused(client, request)
    assert (error.code, error.status) == (ErrorCode.BODY_HASH_MISMATCH, 401)
    empty = platform.request(body=b"", signed_body=b"x", clock=clock)
    assert refused(client, empty).code == ErrorCode.BODY_HASH_MISMATCH


def test_a_signature_is_proven_from_the_headers_alone(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request("POST", "/v1/echo", body=b'{"q":1}', caller=CALLER, clock=clock)
    unread = replace(request, body=None)

    wrong = edit(unread, request_id="another-request")
    with pytest.raises(FartherShoreError) as caught:
        client.check_signature(wrong)
    assert caught.value.code == ErrorCode.BAD_SIGNATURE
    with pytest.raises(FartherShoreError) as caught:
        asyncio.run(client.check_signature_async(wrong))
    assert caught.value.code == ErrorCode.BAD_SIGNATURE

    # The signature covers the signed body hash, which the body must match.
    proof = client.check_signature(unread)
    tampered = replace(request, body=b"{}", proof=proof)
    assert refused(client, tampered).code == ErrorCode.BODY_HASH_MISMATCH
    # A proof for one request proves nothing about another.
    other = replace(edit(request, request_id="another-request"), proof=proof)
    assert refused(client, other).code == ErrorCode.BAD_SIGNATURE
    # Nor does a proof from another client.
    elsewhere = platform.client(_now=clock)
    assert refused(elsewhere, replace(edit(request, signature="AAAA"), proof=proof)).code == (
        ErrorCode.BAD_SIGNATURE
    )

    proven = asyncio.run(client.check_signature_async(unread))
    context = client.verify_request(replace(request, proof=proven))
    assert context.request_id == request.headers["x-fs-request-id"]


def test_a_body_that_arrives_after_the_window_is_refused(
    platform: Platform, client: Client, clock: Clock
) -> None:
    # A request id is remembered only as long as the window. Without this, a
    # captured request could be replayed by sending its headers in time and
    # its body late.
    request = platform.request("POST", "/v1/echo", body=b'{"q":1}', caller=CALLER, clock=clock)
    proof = client.check_signature(replace(request, body=None))
    clock.advance(66)
    stale = refused(client, replace(request, proof=proof))
    assert (stale.code, stale.status) == (ErrorCode.EXPIRED_SIGNATURE, 401)


def test_a_proven_signature_is_not_verified_again(
    platform: Platform, client: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = platform.request("POST", "/v1/echo", body=b'{"q":1}', caller=CALLER, clock=clock)
    proof = client.check_signature(replace(request, body=None))
    calls: list[str] = []
    verify = _wire.verify

    def counted(canonical: str, signature: str, key: Any) -> bool:
        calls.append(canonical)
        return verify(canonical, signature, key)

    monkeypatch.setattr(_wire, "verify", counted)
    client.verify_request(replace(request, proof=proof))
    assert calls == []


def test_an_exempt_body_is_signed_as_a_marker(
    platform: Platform, client: Client, clock: Clock
) -> None:
    signed = platform.request(content_type="application/octet-stream", clock=clock)
    exempt = IncomingRequest(
        method=signed.method, path=signed.path, headers=signed.headers, body_exempt=True
    )
    assert client.verify_request(exempt).body_hash == "STREAM"
    again = platform.request(content_type="application/octet-stream", clock=clock)
    assert refused(client, again).code == ErrorCode.BODY_HASH_MISMATCH


def test_body_too_large(platform: Platform, client: Client, clock: Clock) -> None:
    body = b"a" * (MAX_BODY_BYTES + 1)
    error = refused(client, platform.request(body=body, clock=clock))
    assert (error.code, error.status) == (ErrorCode.BODY_TOO_LARGE, 413)
    assert error.to_response() == (413, {"error": ErrorCode.BODY_TOO_LARGE})


def test_a_body_at_the_ceiling_is_accepted(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(body=b"a" * MAX_BODY_BYTES, clock=clock))


def test_route_mismatch_for_another_business_or_backend(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(clock=clock)
    error = refused(client, edit(request, business_id="biz_other"))
    assert (error.code, error.status) == (ErrorCode.ROUTE_MISMATCH, 401)
    other = platform.request(backend_id="be_other", clock=clock)
    assert refused(client, other).code == ErrorCode.ROUTE_MISMATCH
    # A backend id changed after signing fails the signature.
    assert refused(client, edit(request, backend_id="be_other")).code == ErrorCode.BAD_SIGNATURE


def test_another_backend_is_refused_without_a_refresh(
    platform: Platform, client: Client, clock: Clock
) -> None:
    """One process is one backend, whatever else its key is attached to."""
    platform.overrides["backendIds"] = ["be_test", "be_sibling"]
    for backend in ("be_unknown", "be_sibling"):
        request = platform.request(backend_id=backend, clock=clock)
        assert refusal(client, request) == (401, {"error": "route_mismatch"})
    assert platform.count("/v1/runtime/bootstrap") == 1


def test_a_request_for_another_secret_key_says_so(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(key_ids=["0" * 64], clock=clock)
    assert refusal(client, request) == (
        401,
        {"error": "unknown_key_id", "reason": "key_not_authorized"},
    )
    shared = platform.request(key_ids=["0" * 64, platform.key_id], clock=clock)
    client.verify_request(shared)


def sign_context(
    platform: Platform, claims: dict[str, Any], clock: Clock, **sign: Any
) -> IncomingRequest:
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
        assert (error.code, error.status) == (ErrorCode.CONTEXT_UNVERIFIED, 401), claims


def test_context_minted_for_another_business_is_refused(
    platform: Platform, client: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Signed properly, so only the business check can refuse it.
    encode = _wire.encode_context
    monkeypatch.setattr(
        _wire, "encode_context", lambda claims: encode({**claims, "businessId": "biz_other"})
    )
    assert refused(client, platform.request(caller=CALLER, clock=clock)).code == (
        ErrorCode.CONTEXT_UNVERIFIED
    )


def test_environment_mismatch_between_context_and_header(
    platform: Platform, client: Client, clock: Clock
) -> None:
    claims = {**member("org-1", "user-1").claims, "environmentId": "env_1"}
    error = refused(client, sign_context(platform, claims, clock))
    assert (error.code, error.status) == (ErrorCode.ENVIRONMENT_MISMATCH, 401)
    absent = {k: v for k, v in member("org-1", "user-1").claims.items() if k != "environmentId"}
    assert (
        refused(client, sign_context(platform, absent, clock)).code
        == ErrorCode.ENVIRONMENT_MISMATCH
    )


def test_environment_mismatch_when_the_key_does_not_serve_production(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["environment"] = {
        "scope": "non-production",
        "accepts": {"production": False, "nonProduction": "all"},
    }
    error = refused(client, platform.request(clock=clock))
    assert (error.code, error.status) == (ErrorCode.ENVIRONMENT_MISMATCH, 401)


def test_a_key_without_an_accepts_list_fails_closed(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["environment"] = {"scope": "env:env_1", "accepts": None}
    assert refused(client, platform.request(clock=clock)).code == ErrorCode.ENVIRONMENT_MISMATCH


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
    assert (error.code, error.status) == (ErrorCode.ENVIRONMENT_UNKNOWN, 401)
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
    assert (error.code, error.status) == (ErrorCode.ROUTE_UNKNOWN, 403)
    assert error.to_response() == (403, {"error": ErrorCode.ROUTE_UNKNOWN, "routeId": "route_new"})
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
    assert refused(client, request).code == ErrorCode.ROUTE_UNKNOWN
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
    assert (error.code, error.status) == (ErrorCode.REPLAYED_NONCE, 401)
    clock.advance(65)
    assert refused(client, request).code == ErrorCode.REPLAYED_NONCE


def test_an_id_is_remembered_for_as_long_as_its_signature_is_accepted(
    platform: Platform, client: Client, clock: Clock
) -> None:
    """A request signed by a clock running ahead stays valid for seventy seconds."""
    request = platform.request(caller=CALLER, at=clock.now + 5)
    client.verify_request(request)
    for _ in range(7):
        clock.advance(10)
        assert refused(client, request).code == ErrorCode.REPLAYED_NONCE
    clock.advance(1)
    assert refused(client, request).code == ErrorCode.EXPIRED_SIGNATURE


def test_a_request_refused_before_the_replay_check_does_not_consume_its_id(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(caller=CALLER, clock=clock)
    assert refused(client, edit(request, signature="A" * 86)).code == ErrorCode.BAD_SIGNATURE
    client.verify_request(request)


class BrokenStore:
    def check_and_remember(self, request_id: str) -> bool:
        raise ConnectionError("store is down")


def test_a_replay_store_that_cannot_answer_refuses_the_request(
    platform: Platform, clock: Clock
) -> None:
    client = platform.client(_now=clock, nonce_store=BrokenStore())
    error = refused(client, platform.request(clock=clock))
    assert error.code == ErrorCode.REPLAYED_NONCE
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
    refused(client, IncomingRequest(method="GET", path="/"))
    assert store.seen == []
    client.verify_request(request)
    assert refused(client, request).code == ErrorCode.REPLAYED_NONCE
    assert store.seen == [request.headers["x-fs-request-id"]] * 2


def test_refusals_come_in_a_fixed_order(platform: Platform, client: Client, clock: Clock) -> None:
    """Each request breaks one more check than the last; the earliest one wins."""
    foreign_key = ["0" * 64]
    everything = {"body": b"x", "signed_body": b"y", "backend_id": "be_other"}
    old = platform.request(at=clock.now - 7 * 86_400)
    broken = edit(
        platform.request(**everything, key_ids=foreign_key, at=clock.now - 400),
        business_id="biz_other",
        certificate=old.headers["x-fs-certificate"],
        signature="A" * 86,
    )
    huge = IncomingRequest(
        method=broken.method,
        path=broken.path,
        headers=broken.headers,
        body=b"a" * (MAX_BODY_BYTES + 1),
    )
    fresh = platform.request(clock=clock).headers["x-fs-certificate"]
    late = edit(
        platform.request(**everything, key_ids=foreign_key, at=clock.now - 400), certificate=fresh
    )
    in_order = [
        (edit(broken, signature=None), "missing_signature"),
        (edit(huge, key_ids=None), "malformed_signature"),
        (huge, "body_too_large"),
        (broken, "route_mismatch"),
        (edit(broken, business_id="biz_test"), "expired_signature"),
        (edit(late, signature="A" * 86), "bad_signature"),
        (late, "expired_signature"),
        (platform.request(**everything, key_ids=foreign_key, clock=clock), "body_hash_mismatch"),
        (
            platform.request(backend_id="be_other", key_ids=foreign_key, clock=clock),
            "unknown_key_id",
        ),
        (
            platform.request(backend_id="be_other", caller=Caller({}), clock=clock),
            "context_unverified",
        ),
        (
            platform.request(backend_id="be_other", route_id="route_new", clock=clock),
            "route_mismatch",
        ),
    ]
    for request, code in in_order:
        assert refused(client, request).code == code
    assert platform.count("/v1/runtime/bootstrap") == 1
    refused_route = platform.request(route_id="route_new", clock=clock)
    assert refused(client, refused_route).code == ErrorCode.ROUTE_UNKNOWN
    assert platform.count("/v1/runtime/bootstrap") == 2


def test_client_needs_a_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FS_SECRET_KEY", raising=False)
    with pytest.raises(FartherShoreError) as missing:
        Client()
    assert missing.value.code == ErrorCode.MISSING_TOKEN
    with pytest.raises(FartherShoreError) as invalid:
        Client(secret_key="sk_live_nope")
    assert invalid.value.code == ErrorCode.INVALID_TOKEN
    monkeypatch.setenv("FS_SECRET_KEY", "fsrt_test_env")
    assert Client()._secret_key == "fsrt_test_env"
    assert Client(secret_key="fsrt_test_code")._secret_key == "fsrt_test_code"


def test_the_api_url_is_never_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FS_CORE_URL", "https://elsewhere.example")
    assert Client(secret_key="fsrt_test_key")._api_url == DEFAULT_API_URL


@pytest.mark.parametrize(
    "options",
    [
        {"secret_key": 1},
        {"api_url": "core.example"},
        {"nonce_store": object()},
        {"instance_id": 7},
        {"logger": "farthershore"},
        {"http_client": "requests"},
        {"trusted_roots": []},
        {"trusted_roots": ()},
        {"trusted_roots": PINNED_PLATFORM_ROOTS[0]},
        {"trusted_roots": [PINNED_PLATFORM_ROOTS[0].public_key]},
        {"trusted_roots": [PlatformRoot("bad kid", PINNED_PLATFORM_ROOTS[0].public_key)]},
        {"trusted_roots": [PlatformRoot("root", "AAAA")]},
        {"trusted_roots": [PlatformRoot("root", "")]},
    ],
)
def test_a_bad_option_is_a_configuration_error(options: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError) as caught:
        Client(**{"secret_key": "fsrt_test_key", **options})
    assert caught.value.code is ErrorCode.INVALID_CONFIGURATION
    assert isinstance(caught.value, (FartherShoreError, ValueError))


def test_no_option_takes_a_webhook_secret_or_a_list_of_environments() -> None:
    names = set(inspect.signature(Client).parameters)
    assert names == {
        "secret_key",
        "api_url",
        "nonce_store",
        "backend",
        "environment",
        "base_path",
        "webhook_store",
        "instance_id",
        "logger",
        "http_client",
        "trusted_roots",
    }


def test_a_client_closes_as_a_context_manager(platform: Platform) -> None:
    with platform.client() as client:
        assert isinstance(client, Client)
    assert client._closed

    async def main() -> Client:
        async with platform.client() as client:
            return client

    assert asyncio.run(main())._closed


def test_an_empty_shared_replay_store_is_used_not_replaced(
    platform: Platform, clock: Clock
) -> None:
    store = MemoryNonceStore()
    first = platform.client(_now=clock, nonce_store=store)
    second = platform.client(_now=clock, nonce_store=store)
    request = platform.request(clock=clock)
    first.verify_request(request)
    assert refused(second, request).code == ErrorCode.REPLAYED_NONCE


def test_an_unknown_environment_with_a_bad_signature_never_refreshes(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    new = platform.preview("pr-new")
    request = edit(platform.request(clock=clock), environment_id=new.id)
    assert refused(client, request).code == ErrorCode.BAD_SIGNATURE
    assert platform.count("/v1/runtime/bootstrap") == 1


def test_an_unknown_environment_and_route_share_one_refresh(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    new = platform.preview("pr-new")
    request = platform.request(environment=new, route_id="route_new", clock=clock)
    assert refused(client, request).code == ErrorCode.ROUTE_UNKNOWN
    assert platform.count("/v1/runtime/bootstrap") == 2


def test_a_later_gate_reuses_the_requests_refresh_when_its_slot_is_spent(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    early = platform.request(route_id="route_new", clock=clock)
    assert refused(client, early).code == ErrorCode.ROUTE_UNKNOWN
    assert platform.count("/v1/runtime/bootstrap") == 2
    new = platform.preview("pr-new")
    platform.overrides["routes"] = [{"id": "route_test"}, {"id": "route_new"}]
    context = client.verify_request(
        platform.request(environment=new, route_id="route_new", clock=clock)
    )
    assert context.route_id == "route_new"
    assert platform.count("/v1/runtime/bootstrap") == 3
