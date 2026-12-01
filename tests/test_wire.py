from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from conftest import load
from farthershore_backend import _wire, body_hash_exempt

VECTORS = load("signing-vectors.json")
PUBLIC = _wire.public_key_from_jwk(VECTORS["key"]["publicJwk"])
PRIVATE = Ed25519PrivateKey.from_private_bytes(
    _wire.decode_base64url(VECTORS["key"]["privateJwk"]["d"])
)


def canonical(vector: dict) -> str:
    given = vector["input"]
    if vector["streamingExempt"]:
        body_hash = _wire.STREAMING_BODY_HASH
    elif vector["bodyUtf8"]:
        body_hash = _wire.hash_body(vector["bodyUtf8"].encode())
    else:
        body_hash = _wire.EMPTY_BODY_SHA256
    assert body_hash == given["bodyHash"]
    context_hash = _wire.hash_body((vector.get("contextTokenUtf8") or "").encode())
    assert context_hash == given["contextHash"]
    return _wire.canonical_string(
        method=given["method"],
        path=given["path"],
        query=given["query"],
        body_hash=body_hash,
        request_id=given["requestId"],
        timestamp=given["timestamp"],
        business_id=given["businessId"],
        backend_id=given["backendId"],
        route_id=given["routeId"],
        policy_version=given["policyVersion"],
        context_hash=context_hash,
        environment_id=given["environmentId"],
    )


def test_there_are_vectors() -> None:
    assert len(VECTORS["vectors"]) >= 5


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda v: v["name"])
def test_signing_vector(vector: dict) -> None:
    text = canonical(vector)
    assert text == vector["expectedCanonicalString"]
    assert _wire.verify(text, vector["expectedSignatureB64Url"], PUBLIC)
    assert _wire.sign(text, PRIVATE) == vector["expectedSignatureB64Url"]
    assert not _wire.verify(text + " ", vector["expectedSignatureB64Url"], PUBLIC)


def test_method_is_upper_cased_in_the_canonical_string() -> None:
    vector = VECTORS["vectors"][0]
    lowered = {**vector, "input": {**vector["input"], "method": vector["input"]["method"].lower()}}
    assert canonical(lowered) == vector["expectedCanonicalString"]


def test_verify_refuses_malformed_input() -> None:
    vector = VECTORS["vectors"][0]
    text, signature = vector["expectedCanonicalString"], vector["expectedSignatureB64Url"]
    with pytest.raises(ValueError):
        _wire.verify(text, "not base64!", PUBLIC)
    with pytest.raises(ValueError):
        _wire.verify(text, signature.replace("-", "+").replace("_", "/") + "+", PUBLIC)
    assert _wire.verify(text, "AAAA", PUBLIC) is False
    x = VECTORS["key"]["publicJwk"]["x"]
    for bad in (
        {"kty": "RSA", "crv": "Ed25519", "x": x},
        {"kty": "OKP", "crv": "P-256", "x": x},
        {"kty": "OKP", "crv": "Ed25519", "x": "AAAA"},
        {"kty": "OKP", "crv": "Ed25519"},
        "nope",
    ):
        with pytest.raises(ValueError):
            _wire.public_key_from_jwk(bad)


@pytest.mark.parametrize(
    ("content_type", "exempt"),
    [
        ("text/event-stream", True),
        ("Application/Octet-Stream", True),
        ("multipart/form-data; boundary=abc", True),
        (" multipart/form-data ;boundary=abc", True),
        ("application/json", False),
        ("application/x-www-form-urlencoded", False),
        ("text/event-stream-ish", False),
        ("", False),
        (None, False),
        ("application/json; x=multipart/form-data", False),
    ],
)
def test_body_hash_exempt(content_type: str | None, exempt: bool) -> None:
    assert body_hash_exempt(content_type) is exempt


def test_context_round_trip_and_refusals() -> None:
    header = _wire.encode_context({"cv": 2, "sub": "mem_1"})
    assert _wire.decode_context(header) == {"cv": 2, "sub": "mem_1"}
    for bad in (
        "",
        "eyJhbGciOiJIUzI1NiJ9.eyJjdiI6Mn0.c2ln",
        header[len("fsctx.") :],
        header[: -len(".v1")],
        "fsctx.e30=.v1",
        "fsctx.bm9wZQ.v1",
        "fsctx.bnVsbA.v1",
        "fsctx.W10.v1",
        "fsctx..v1",
        "fsctx.TmFO.v1",
        "fsctx." + "A" * (16 * 1024) + ".v1",
    ):
        assert _wire.decode_context(bad) is None, bad


def test_wire_text_round_trips_bytes_that_are_not_utf8() -> None:
    raw = b"/caf\xe9/\xc3\xa9"
    assert _wire.to_bytes(raw.decode("utf-8", "surrogateescape")) == raw


def test_secret_key_kind() -> None:
    assert _wire.secret_key_kind("fsrt_live_x") == "live"
    assert _wire.secret_key_kind("fsrt_test_x") == "test"
    assert _wire.secret_key_kind("sk_live_x") is None
