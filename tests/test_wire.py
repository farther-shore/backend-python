from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from farthershore_backend import _wire, body_hash_exempt


def test_a_signature_verifies_only_the_text_it_was_made_for() -> None:
    private = Ed25519PrivateKey.generate()
    signature = _wire.sign("method:GET", private)
    assert _wire.verify("method:GET", signature, private.public_key())
    assert not _wire.verify("method:GET ", signature, private.public_key())
    assert _wire.verify("method:GET", "AAAA", private.public_key()) is False


@pytest.mark.parametrize(
    "text",
    ["", "not base64!", "+_8", "/w", "_w==", "_w\n", " _w", "_x", "A", "AAAAA", "é", "\udcff"],
)
def test_base64url_has_one_spelling(text: str) -> None:
    with pytest.raises(ValueError):
        _wire.decode_base64url(text)


def test_base64url_round_trips() -> None:
    for raw in (b"\xff", b"\x00\x00", b"abc", bytes(range(64))):
        assert _wire.decode_base64url(_wire.encode_base64url(raw)) == raw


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


def test_is_secret_key() -> None:
    assert _wire.is_secret_key("fsrt_live_x")
    assert _wire.is_secret_key("fsrt_test_x")
    assert not _wire.is_secret_key("sk_live_x")
