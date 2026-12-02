"""The signature scheme of platform webhooks.

Deliveries are signed with the Standard Webhooks scheme: HMAC-SHA256 over
``<webhook-id>.<webhook-timestamp>.<body>``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from . import _names
from ._errors import WebhookVerificationError
from ._vocabulary import WebhookVerificationReason

TOLERANCE_SECONDS = 300
SECRET_PREFIX = "fswh_"
# The prefix of a Standard Webhooks secret, also accepted.
_STANDARD_SECRET_PREFIX = "whsec_"
# The scheme version of a signature: "v1,<base64 HMAC>".
_SIGNATURE_VERSION = "v1,"

_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_NOT_BASE64 = re.compile(r"[^A-Za-z0-9+/]")


@dataclass(frozen=True)
class WebhookDelivery:
    """A delivery that passed :func:`verify_webhook`.

    Attributes:
        id: The ``webhook-id``. It is the same on every retry and redelivery
            of one event.
        signed_at: When this attempt was signed.
    """

    id: str
    signed_at: datetime


def _decode_base64(text: str) -> bytes:
    cleaned = _NOT_BASE64.sub("", text.replace("-", "+").replace("_", "/"))
    cleaned = cleaned[: len(cleaned) - (len(cleaned) % 4 == 1)]
    try:
        return base64.b64decode(cleaned + "=" * (-len(cleaned) % 4))
    except binascii.Error:
        return b""


def secret_key_bytes(secret: str) -> bytes:
    """Resolve a signing secret to its HMAC key.

    An empty key is refused: anyone could reproduce it.
    """
    if secret.startswith(SECRET_PREFIX):
        key = _decode_base64(secret[len(SECRET_PREFIX) :])
    elif secret.startswith(_STANDARD_SECRET_PREFIX):
        key = _decode_base64(secret[len(_STANDARD_SECRET_PREFIX) :])
    else:
        key = secret.encode("utf-8")
    if not key:
        raise ValueError("webhook secret resolves to an empty signing key")
    return key


def _mac(key: bytes, delivery_id: str, timestamp: int, body: bytes) -> bytes:
    content = f"{delivery_id}.{timestamp}.".encode("utf-8", "surrogateescape") + body
    return hmac.new(key, content, hashlib.sha256).digest()


def sign_webhook(
    *, secrets: Sequence[str], delivery_id: str, timestamp: int, body: bytes
) -> dict[str, str]:
    """Build the three signature headers for one delivery."""
    if not secrets:
        raise ValueError("at least one secret is required")
    signatures = [
        _SIGNATURE_VERSION
        + base64.b64encode(_mac(secret_key_bytes(s), delivery_id, timestamp, body)).decode()
        for s in secrets
    ]
    return {
        _names.HEADER_WEBHOOK_ID: delivery_id,
        _names.HEADER_WEBHOOK_TIMESTAMP: str(timestamp),
        _names.HEADER_WEBHOOK_SIGNATURE: " ".join(signatures),
    }


def signed_fields(
    headers: Mapping[str, str], now: float, tolerance_seconds: int
) -> tuple[str, int, str]:
    """Return the delivery id, timestamp and signatures, checked without a secret."""
    delivery_id = headers.get(_names.HEADER_WEBHOOK_ID)
    timestamp_raw = headers.get(_names.HEADER_WEBHOOK_TIMESTAMP)
    signature_raw = headers.get(_names.HEADER_WEBHOOK_SIGNATURE)
    if not delivery_id or not timestamp_raw or not signature_raw:
        raise WebhookVerificationError(WebhookVerificationReason.MISSING_HEADERS)
    if not _TIMESTAMP.fullmatch(timestamp_raw):
        raise WebhookVerificationError(WebhookVerificationReason.INVALID_TIMESTAMP)
    timestamp = int(timestamp_raw)
    if abs(math.floor(now) - timestamp) > tolerance_seconds:
        raise WebhookVerificationError(WebhookVerificationReason.TIMESTAMP_OUT_OF_TOLERANCE)
    return delivery_id, timestamp, signature_raw


def matching_secrets(
    body: bytes,
    headers: Mapping[str, str],
    secrets: Sequence[str],
    now: float,
    tolerance_seconds: int,
) -> tuple[str, int, list[str]]:
    """Return the delivery id, its timestamp and the secrets that verify it."""
    delivery_id, timestamp, signature_raw = signed_fields(headers, now, tolerance_seconds)
    presented = [
        _decode_base64(entry[len(_SIGNATURE_VERSION) :])
        for entry in signature_raw.split(" ")
        if entry.startswith(_SIGNATURE_VERSION)
    ]
    matching: list[str] = []
    for secret in secrets:
        try:
            key = secret_key_bytes(secret)
        except ValueError:
            continue
        expected = _mac(key, delivery_id, timestamp, body)
        if any(hmac.compare_digest(candidate, expected) for candidate in presented):
            matching.append(secret)
    if not matching:
        raise WebhookVerificationError(WebhookVerificationReason.NO_MATCHING_SIGNATURE)
    return delivery_id, timestamp, matching


def lower(headers: Mapping[str, str]) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items()}


def verify_webhook(
    body: bytes | str,
    headers: Mapping[str, str],
    secrets: Sequence[str],
    *,
    tolerance_seconds: int = TOLERANCE_SECONDS,
    now: float | None = None,
) -> WebhookDelivery:
    """Check one webhook delivery's signature and timestamp.

    This is the low-level check, for a receiver you mount yourself. The
    middleware already answers ``/_fs/webhooks`` and calls the handlers
    registered with :meth:`Client.on`.

    Args:
        body: The raw request body, exactly as received.
        headers: The request headers. Names are matched without regard to
            case.
        secrets: The accepted signing secrets. Pass the current and the
            previous one while rotating.
        tolerance_seconds: How far the delivery's timestamp may be from the
            clock, in either direction.
        now: The current time as seconds since the epoch. Defaults to the
            system clock.

    Raises:
        WebhookVerificationError: The delivery is not authentic or not
            recent.
    """
    if isinstance(body, str):
        raw = body.encode("utf-8")
    else:
        raw = bytes(body)
    if now is None:
        now = time.time()
    delivery_id, timestamp, _ = matching_secrets(
        raw, lower(headers), secrets, now, tolerance_seconds
    )
    return WebhookDelivery(
        id=delivery_id, signed_at=datetime.fromtimestamp(timestamp, tz=timezone.utc)
    )
