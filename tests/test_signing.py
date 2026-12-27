"""Signatures against the shared vectors, and against text the platform never writes."""

from __future__ import annotations

import base64
from dataclasses import replace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from conftest import DATA, load
from farthershore_backend import (
    PINNED_PLATFORM_ROOTS,
    ErrorCode,
    PlatformRoot,
    SignatureRefusalReason,
    _names,
    _signing,
    _wire,
)
from farthershore_backend._testing_keys import issue_certificate, public_text

VECTORS = load("request-signing-v2.json")
ROOTS = tuple(PlatformRoot(root["kid"], root["publicKey"]) for root in VECTORS["roots"])
# How the shared vectors name a mismatch that is not about the signature.
BACKEND_MISMATCH = "backend_mismatch"
ENVIRONMENT_MISMATCH = "environment_mismatch"
BUSINESS_MISMATCH = "business_mismatch"
NOW = VECTORS["requests"][0]["now"]


def request_claims(signed: dict[str, Any]) -> _signing.RequestClaims:
    return _signing.RequestClaims(
        method=signed["method"],
        path=signed["path"],
        query=signed["query"],
        body_hash=signed["bodyHash"],
        request_id=signed["requestId"],
        timestamp=signed["timestamp"],
        business_id=signed["businessId"],
        backend_id=signed["backendId"],
        environment_id=signed["environmentId"],
        environment_epoch=signed["environmentEpoch"],
        route_id=signed["routeId"],
        policy_version=signed["policyVersion"],
        context_hash=signed["contextHash"],
        key_ids=tuple(signed["keyIds"]),
        report_url=signed["reportUrl"],
    )


def webhook_claims(signed: dict[str, Any]) -> _signing.WebhookClaims:
    return _signing.WebhookClaims(
        webhook_id=signed["webhookId"],
        timestamp=signed["timestamp"],
        business_id=signed["businessId"],
        environment_id=signed["environmentId"],
        event_type=signed["eventType"],
        body_hash=signed["bodyHash"],
        key_ids=tuple(signed["keyIds"]),
    )


def verdict(claims: Any, vector: dict[str, Any], **changes: Any) -> str:
    """Return ``ok``, the precise reason of a refusal, or its code."""
    given = {
        "certificate": vector["certificate"],
        "signature": vector["signature"],
        "body_hash": vector["recomputedBodyHash"],
        "key_id": vector["ownKeyId"],
        "roots": ROOTS,
        "now": vector["now"],
        **changes,
    }
    try:
        _signing.verify_signed(claims, **given)
    except _signing.SignatureRefused as refused:
        if refused.reason is not None:
            return refused.reason.value
        return refused.code.value
    configured, signed = vector.get("configured", {}), vector["signed"]
    if configured.get("businessId", signed["businessId"]) != signed["businessId"]:
        return BUSINESS_MISMATCH
    if configured.get("backendId", signed.get("backendId")) != signed.get("backendId"):
        return BACKEND_MISMATCH
    if configured.get("environmentId", signed["environmentId"]) != signed["environmentId"]:
        return ENVIRONMENT_MISMATCH
    return "ok"


def test_the_constants_are_the_shared_ones() -> None:
    shared = VECTORS["constants"]
    assert shared["windowSeconds"] == _wire.SIGNATURE_WINDOW_SECONDS
    assert shared["clockSkewSeconds"] == _wire.CLOCK_SKEW_SECONDS
    assert shared["certificateMaxLifetimeSeconds"] == _signing._CERTIFICATE_MAX_LIFETIME
    assert shared["maxKeyIds"] == _signing._MAX_KEY_IDS
    assert _wire.REPLAY_RETENTION_SECONDS == 60 + 2 * 5
    assert shared["requestHeaders"] == {
        "signature": _names.HEADER_SIGNATURE,
        "certificate": _names.HEADER_CERTIFICATE,
        "keyIds": _names.HEADER_KEY_IDS,
        "environmentEpoch": _names.HEADER_ENVIRONMENT_EPOCH,
        "reportUrl": _names.HEADER_REPORT_URL,
    }
    assert shared["webhookHeaders"] == {
        "signature": _names.HEADER_WEBHOOK_SIGNATURE,
        "certificate": _names.HEADER_CERTIFICATE,
        "webhookId": _names.HEADER_WEBHOOK_ID,
        "timestamp": _names.HEADER_WEBHOOK_TIMESTAMP,
        "keyIds": _names.HEADER_KEY_IDS,
    }


def test_there_are_vectors() -> None:
    assert len(VECTORS["requests"]) >= 21
    assert len(VECTORS["webhooks"]) >= 4


@pytest.mark.parametrize("vector", VECTORS["requests"], ids=lambda vector: vector["name"])
def test_request_vector(vector: dict[str, Any]) -> None:
    claims = request_claims(vector["signed"])
    kid = vector["signed"]["certificateKid"]
    assert claims.canonical(kid) == vector["expectedCanonicalString"]
    assert verdict(claims, vector) == vector["expected"]


@pytest.mark.parametrize("vector", VECTORS["webhooks"], ids=lambda vector: vector["name"])
def test_webhook_vector(vector: dict[str, Any]) -> None:
    claims = webhook_claims(vector["signed"])
    kid = vector["signed"]["certificateKid"]
    assert claims.canonical(kid) == vector["expectedCanonicalString"]
    assert verdict(claims, vector) == vector["expected"]


@pytest.mark.parametrize("entry", VECTORS["secrets"], ids=lambda entry: entry["name"])
def test_a_key_id_is_the_hash_of_the_secret_key(entry: dict[str, str]) -> None:
    assert _signing.secret_key_id(entry["secret"]) == entry["keyId"]


def test_the_pinned_roots_are_usable_and_are_not_the_test_roots() -> None:
    assert len(PINNED_PLATFORM_ROOTS) == 4
    assert len({root.kid for root in PINNED_PLATFORM_ROOTS}) == 4
    for root in PINNED_PLATFORM_ROOTS:
        _signing.check_root(root)
    assert not {root.public_key for root in PINNED_PLATFORM_ROOTS} & {
        root.public_key for root in ROOTS
    }
    vector = VECTORS["requests"][0]
    claims = request_claims(vector["signed"])
    assert verdict(claims, vector, roots=PINNED_PLATFORM_ROOTS) == (
        SignatureRefusalReason.UNKNOWN_PLATFORM_ROOT
    )


def test_the_window_has_exact_edges() -> None:
    vector = VECTORS["requests"][0]
    claims = request_claims(vector["signed"])
    signed_at = claims.timestamp
    for age, expected in ((-6, "expired_signature"), (-5, "ok"), (65, "ok")):
        assert verdict(claims, vector, now=signed_at + age) == expected
    assert verdict(claims, vector, now=signed_at + 66) == ErrorCode.EXPIRED_SIGNATURE
    assert verdict(claims, vector, now=signed_at + 65.1) == ErrorCode.EXPIRED_SIGNATURE


@pytest.mark.parametrize(
    "text",
    ["", "+5", "-5", " 5", "5 ", "5\n", "05", "1_0", "5.0", "1e3", "٣", "²", "9" * 16, "9" * 5000],
)
def test_an_integer_has_one_spelling(text: str) -> None:
    with pytest.raises(ValueError):
        _signing.parse_integer(text)


def test_canonical_integers_are_read() -> None:
    assert [_signing.parse_integer(text) for text in ("0", "7", "1800000000")] == [0, 7, 1800000000]
    assert _signing.parse_integer(str(2**53 - 1)) == 2**53 - 1


def test_key_ids_are_sorted_unique_and_at_most_sixteen() -> None:
    ids = [f"{index:064x}" for index in range(17)]
    assert _signing.parse_key_ids(",".join(ids[:16])) == tuple(ids[:16])
    for text in (
        "",
        ",".join(ids),
        f"{ids[1]},{ids[0]}",
        f"{ids[0]},{ids[0]}",
        f"{ids[0]},",
        f"{ids[0]}, {ids[1]}",
        f"{ids[0]}\n",
        "A" * 64,
        "a" * 63,
        "٣" * 64,
    ):
        with pytest.raises(ValueError):
            _signing.parse_key_ids(text)


@pytest.mark.parametrize(
    "address",
    [
        "",
        "http://api.example.test/x",
        "HTTPX://api.example.test",
        "https://",
        "https:///path",
        "https://user@api.example.test/x",
        "https://user:pw@api.example.test/x",
        "https://@api.example.test/x",
        "https://api.example.test/x\n",
        "https://api.example.test/\tx",
        "https://api.example.test/a b",
        "https://api.example.test:port/x",
        "https://api.example.test:99999/x",
        "https://[::1/x",
        "https://api.example.test\\@evil.test/",
        "//api.example.test/x",
        "https://exämple.test/x",
        "https://api.example.test/\udcff",
    ],
)
def test_a_report_address_that_usage_must_not_go_to_is_refused(address: str) -> None:
    with pytest.raises(ValueError):
        _signing.check_report_url(address)


def test_report_addresses_the_platform_signs_are_accepted() -> None:
    for address in (
        "https://api.example.test/_fs/usage/reports",
        "https://api.example.test:8443/x?y=1",
        "https://[::1]:8443/x",
    ):
        _signing.check_report_url(address)


@pytest.mark.parametrize("break_", ["\n", "\r", "\r\n"])
@pytest.mark.parametrize("field", ["path", "query", "request_id", "route_id", "environment_id"])
def test_a_line_break_in_a_signed_field_never_verifies(field: str, break_: str) -> None:
    vector = VECTORS["requests"][0]
    claims = replace(request_claims(vector["signed"]), **{field: f"a{break_}b"})
    assert verdict(claims, vector) == ErrorCode.BAD_SIGNATURE


def test_text_that_is_not_utf8_never_verifies_and_never_raises() -> None:
    vector = VECTORS["requests"][0]
    for text in ("\ud800", "caf\udce9", "\udfff"):
        claims = replace(request_claims(vector["signed"]), route_id=text)
        assert verdict(claims, vector) == ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize(
    "change",
    [
        lambda text: "",
        lambda text: text + "=",
        lambda text: text + "\n",
        lambda text: " " + text,
        lambda text: text[:-4],
        lambda text: text[:10] + "!" + text[10:],
        lambda text: text + "AAAA",
        lambda text: "é" + text[1:],
        lambda text: "\udcff" + text[1:],
        lambda text: "AAAA",
    ],
)
def test_a_signature_has_one_spelling(change: Any) -> None:
    vector = VECTORS["requests"][0]
    claims = request_claims(vector["signed"])
    assert verdict(claims, vector, signature=change(vector["signature"])) == (
        ErrorCode.BAD_SIGNATURE
    )


def _seal(text: bytes, root: Ed25519PrivateKey) -> str:
    return f"{_wire.encode_base64url(text)}.{_wire.encode_base64url(root.sign(text))}"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda text: text, "ok"),
        (lambda text: text + "\n", "certificate_invalid"),
        (lambda text: text + "\nextra:1", "certificate_invalid"),
        (lambda text: text.replace("\n", "\r\n"), "certificate_invalid"),
        (lambda text: text.replace("\n", "\u2028"), "certificate_invalid"),
        (lambda text: text.replace("fs-certificate:1", "fs-certificate:2"), "certificate_invalid"),
        (lambda text: text.replace("purpose:request", "purpose:webhook"), "certificate_invalid"),
        (lambda text: text.replace("purpose:request", "purpose:any"), "certificate_invalid"),
        (lambda text: text.replace("kid:signer", "kid:sig ner"), "certificate_invalid"),
        (lambda text: text.replace("kid:signer", "kid:" + "a" * 65), "certificate_invalid"),
        (lambda text: text.replace("not-before:", "not-before:0"), "certificate_invalid"),
        (lambda text: text.replace("not-before:", "not-before:+"), "certificate_invalid"),
        (lambda text: text.replace("not-after:", "not-after:1_"), "certificate_invalid"),
        (lambda text: text.replace("public-key:", "public-key:A"), "certificate_invalid"),
        (lambda text: "\n".join(reversed(text.split("\n"))), "certificate_invalid"),
        (lambda text: text.replace("root-kid:root", "root-kid:other"), "unknown_platform_root"),
    ],
)
def test_a_certificate_has_one_spelling_even_when_a_trusted_root_signed_it(
    change: Any, expected: str
) -> None:
    root, signer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    vector = VECTORS["requests"][0]
    claims = request_claims(vector["signed"])
    certificate = _signing.Certificate(
        purpose="request",
        kid="signer",
        public_key=public_text(signer),
        not_before=NOW - 60,
        not_after=NOW + 60,
        root_kid="root",
    )
    sealed = _seal(change(certificate.text()).encode(), root)
    assert (
        verdict(
            claims,
            vector,
            certificate=sealed,
            signature=_wire.sign(claims.canonical("signer"), signer),
            roots=(PlatformRoot("root", public_text(root)),),
        )
        == expected
    )


def test_a_certificate_that_is_not_text_is_invalid() -> None:
    root = Ed25519PrivateKey.generate()
    vector = VECTORS["requests"][0]
    claims = request_claims(vector["signed"])
    genuine = vector["certificate"]
    for certificate in (
        "",
        ".",
        "a.b",
        genuine.replace(".", ""),
        genuine + ".",
        genuine + "=",
        "\udcff" + genuine,
        _seal(b"\xff\xfe", root),
        base64.b64encode(b"x" * 100_000).decode(),
    ):
        assert verdict(claims, vector, certificate=certificate) == (
            SignatureRefusalReason.CERTIFICATE_INVALID
        ), certificate[:40]


@pytest.mark.parametrize(
    ("not_before", "not_after", "expected"),
    [
        (NOW + 5, NOW + 60, "ok"),
        (NOW + 6, NOW + 60, "certificate_expired"),
        (NOW - 60, NOW - 5, "ok"),
        (NOW - 60, NOW - 6, "certificate_expired"),
        (NOW - 60, NOW - 60 + 604_800, "ok"),
        (NOW - 60, NOW - 60 + 604_801, "certificate_expired"),
        (NOW, NOW, "certificate_expired"),
        (NOW + 3, NOW - 3, "certificate_expired"),
    ],
)
def test_the_validity_of_a_certificate_has_exact_edges(
    not_before: int, not_after: int, expected: str
) -> None:
    root, signer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    vector = VECTORS["requests"][0]
    claims = request_claims(vector["signed"])
    certificate = _signing.Certificate(
        purpose="request",
        kid="signer",
        public_key=public_text(signer),
        not_before=not_before,
        not_after=not_after,
        root_kid="root",
    )
    assert (
        verdict(
            claims,
            vector,
            certificate=issue_certificate(certificate, root),
            signature=_wire.sign(claims.canonical("signer"), signer),
            roots=(PlatformRoot("root", public_text(root)),),
        )
        == expected
    )


def test_the_package_ships_no_private_key() -> None:
    """The shared vectors carry test keys. None of them is in the package."""
    package = DATA.parent.parent / "src" / "farthershore_backend"
    source = "".join(path.read_text() for path in package.glob("*.py"))
    for root in VECTORS["roots"]:
        assert root["publicKey"] not in source
