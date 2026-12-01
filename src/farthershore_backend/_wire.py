"""The wire format shared by every Farther Shore backend SDK."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from typing import Any, NoReturn

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

HEADER_SIGNATURE = "x-fs-signature"
HEADER_KEY_ID = "x-fs-key-id"
HEADER_REQUEST_ID = "x-fs-request-id"
HEADER_TIMESTAMP = "x-fs-timestamp"
HEADER_BUSINESS_ID = "x-fs-business-id"
HEADER_ENVIRONMENT_ID = "x-fs-environment-id"
HEADER_BACKEND_ID = "x-fs-backend-id"
HEADER_ROUTE_ID = "x-fs-route-id"
HEADER_POLICY_VERSION = "x-fs-policy-version"
HEADER_BODY_HASH = "x-fs-body-hash"
HEADER_CONTEXT = "x-fs-context"

HEADER_METERING = "x-fs-metering"
HEADER_METERING_SIGNATURE = "x-fs-metering-sig"
HEADER_METERING_TOKEN = "x-fs-metering-token"

HEADER_PREFIX = "x-fs-"

MAX_BODY_BYTES = 10 * 1024 * 1024
EMPTY_BODY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
STREAMING_BODY_HASH = "STREAM"

CLOCK_SKEW_SECONDS = 5
REPLAY_WINDOW_SECONDS = 300

_CONTEXT_PREFIX = "fsctx."
_CONTEXT_SUFFIX = ".v1"
_MAX_CONTEXT_LENGTH = 16 * 1024

_EXEMPT_CONTENT_TYPES = frozenset(
    {"text/event-stream", "application/octet-stream", "multipart/form-data"}
)

_BASE64URL = re.compile(r"[A-Za-z0-9_-]*")
_BASE64URL_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")


def body_hash_exempt(content_type: str | None) -> bool:
    """Return whether requests with this content type are verified without reading the body.

    True for ``text/event-stream``, ``application/octet-stream`` and
    ``multipart/form-data``. Matching ignores case and parameters such as a
    multipart boundary.
    """
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().lower() in _EXEMPT_CONTENT_TYPES


def to_bytes(text: str) -> bytes:
    """Encode text read off the wire back to the exact bytes that were sent."""
    return text.encode("utf-8", "surrogateescape")


def hash_body(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def canonical_string(
    *,
    method: str,
    path: str,
    query: str,
    body_hash: str,
    request_id: str,
    timestamp: int,
    business_id: str,
    backend_id: str,
    route_id: str,
    policy_version: str,
    context_hash: str,
    environment_id: str,
) -> str:
    return "\n".join(
        (
            f"method:{method.upper()}",
            f"path:{path}",
            f"query:{query}",
            f"body-hash:{body_hash}",
            f"request-id:{request_id}",
            f"timestamp:{timestamp}",
            f"business-id:{business_id}",
            f"backend-id:{backend_id}",
            f"route-id:{route_id}",
            f"policy-version:{policy_version}",
            f"context-hash:{context_hash}",
            f"environment-id:{environment_id}",
        )
    )


def decode_base64url(value: str) -> bytes:
    """Decode unpadded or padded base64url, refusing any other character."""
    stripped = value.rstrip("=")
    if not _BASE64URL.fullmatch(stripped) or len(stripped) % 4 == 1:
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))


def encode_base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def public_key_from_jwk(jwk: Any) -> Ed25519PublicKey:
    if not isinstance(jwk, dict) or jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
        raise ValueError("not an Ed25519 key")
    x = jwk.get("x")
    if not isinstance(x, str):
        raise ValueError("malformed public key")
    raw = decode_base64url(x)
    if len(raw) != 32:
        raise ValueError("malformed public key")
    return Ed25519PublicKey.from_public_bytes(raw)


def verify(canonical: str, signature: str, key: Ed25519PublicKey) -> bool:
    """Check an Ed25519 signature. Raises ValueError when it cannot be decoded."""
    raw = decode_base64url(signature)
    if len(raw) != 64:
        return False
    try:
        key.verify(raw, to_bytes(canonical))
    except InvalidSignature:
        return False
    return True


def sign(canonical: str, key: Ed25519PrivateKey) -> str:
    return encode_base64url(key.sign(to_bytes(canonical)))


def hmac_base64url(payload: bytes, secret: str) -> str:
    return encode_base64url(hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest())


def _refuse_constant(_: str) -> NoReturn:
    raise ValueError("not JSON")


def loads_strict(data: bytes | str) -> Any:
    """Parse JSON, refusing the NaN and Infinity literals Python accepts by default."""
    return json.loads(data, parse_constant=_refuse_constant)


def decode_context(header: str) -> dict[str, Any] | None:
    if (
        not header
        or len(header) > _MAX_CONTEXT_LENGTH
        or not header.startswith(_CONTEXT_PREFIX)
        or not header.endswith(_CONTEXT_SUFFIX)
    ):
        return None
    segment = header[len(_CONTEXT_PREFIX) : len(header) - len(_CONTEXT_SUFFIX)]
    if not _BASE64URL_SEGMENT.fullmatch(segment):
        return None
    try:
        claims = loads_strict(decode_base64url(segment))
    except (ValueError, RecursionError):
        return None
    return claims if isinstance(claims, dict) else None


def encode_context(claims: dict[str, Any]) -> str:
    data = json.dumps(claims, separators=(",", ":")).encode("utf-8")
    return _CONTEXT_PREFIX + encode_base64url(data) + _CONTEXT_SUFFIX


def secret_key_kind(key: str) -> str | None:
    if key.startswith("fsrt_live_"):
        return "live"
    if key.startswith("fsrt_test_"):
        return "test"
    return None
