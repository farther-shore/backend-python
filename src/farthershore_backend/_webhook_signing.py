"""Verifying a platform webhook delivery.

A delivery is signed like a request: a pinned platform root certifies the
signing key, and the signature names the secret keys that may receive the
event. Nothing is fetched and no separate signing secret exists.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from . import _names, _signing, _wire
from ._errors import ConfigurationError, WebhookVerificationError
from ._vocabulary import ErrorCode, WebhookVerificationReason

_TIMESTAMP = re.compile(r"0|[1-9][0-9]{0,11}")
# What a verification error adds to its reason when no refusal code says it.
_DETAIL_KEY_IDS: Final = "key_ids"
_DETAIL_BODY: Final = "malformed_body"


@dataclass(frozen=True)
class WebhookDelivery:
    """A delivery that passed :func:`verify_webhook`.

    Attributes:
        id: The delivery id. It is the same on every retry and redelivery of
            one event.
        signed_at: When this attempt was signed.
        business_id: The business the event is for.
        environment_id: The environment it happened in, or ``None`` for
            production.
        type: The event type.
    """

    id: str
    signed_at: datetime
    business_id: str
    environment_id: str | None
    type: str


def lower(headers: Mapping[str, str]) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items()}


def _claims_of(body: bytes) -> tuple[dict[str, Any], str, str, str]:
    """Return the envelope, and the business, environment and type it states."""
    envelope = _wire.loads_strict(body)
    if not isinstance(envelope, dict):
        raise ValueError("not an event")
    business_id, event_type = envelope.get("businessId"), envelope.get("type")
    environment_id = envelope.get("environmentId")
    if environment_id is None:
        environment_id = ""
    if not all(isinstance(value, str) for value in (business_id, event_type, environment_id)):
        raise ValueError("not an event")
    return envelope, str(business_id), environment_id, str(event_type)


def check_delivery(
    body: bytes,
    headers: Mapping[str, str],
    *,
    key_id: str,
    roots: Sequence[_signing.PlatformRoot],
    now: float,
) -> tuple[WebhookDelivery, dict[str, Any]]:
    """Verify a delivery and return it with its envelope. Header names are lower case."""
    signature = headers.get(_names.HEADER_WEBHOOK_SIGNATURE)
    certificate = headers.get(_names.HEADER_CERTIFICATE)
    delivery_id = headers.get(_names.HEADER_WEBHOOK_ID)
    timestamp_raw = headers.get(_names.HEADER_WEBHOOK_TIMESTAMP)
    key_ids_raw = headers.get(_names.HEADER_KEY_IDS)
    if not signature or not certificate or not delivery_id or not timestamp_raw or not key_ids_raw:
        raise WebhookVerificationError(WebhookVerificationReason.MISSING_HEADERS)
    if not _TIMESTAMP.fullmatch(timestamp_raw):
        raise WebhookVerificationError(WebhookVerificationReason.INVALID_TIMESTAMP)
    try:
        key_ids = _signing.parse_key_ids(key_ids_raw)
    except ValueError:
        raise WebhookVerificationError(
            WebhookVerificationReason.MISSING_HEADERS, _DETAIL_KEY_IDS
        ) from None
    try:
        envelope, business_id, environment_id, event_type = _claims_of(body)
    except (ValueError, RecursionError):
        raise WebhookVerificationError(
            WebhookVerificationReason.NO_MATCHING_SIGNATURE, _DETAIL_BODY
        ) from None
    timestamp = int(timestamp_raw)
    body_hash = _wire.hash_body(body)
    try:
        _signing.verify_signed(
            _signing.WebhookClaims(
                webhook_id=delivery_id,
                timestamp=timestamp,
                business_id=business_id,
                environment_id=environment_id,
                event_type=event_type,
                body_hash=body_hash,
                key_ids=key_ids,
            ),
            certificate=certificate,
            signature=signature,
            body_hash=body_hash,
            key_id=key_id,
            roots=roots,
            now=now,
        )
    except _signing.SignatureRefused as refused:
        reason = WebhookVerificationReason.NO_MATCHING_SIGNATURE
        # An expired certificate is not a late delivery: a retry would carry
        # a newer timestamp and be refused all the same.
        if refused.code is ErrorCode.EXPIRED_SIGNATURE and refused.reason is None:
            reason = WebhookVerificationReason.TIMESTAMP_OUT_OF_TOLERANCE
        detail = refused.code.value
        if refused.reason is not None:
            detail = refused.reason.value
        raise WebhookVerificationError(reason, detail) from None
    delivery = WebhookDelivery(
        id=delivery_id,
        signed_at=datetime.fromtimestamp(timestamp, tz=UTC),
        business_id=business_id,
        environment_id=environment_id or None,
        type=event_type,
    )
    return delivery, envelope


def verify_webhook(
    body: bytes | str,
    headers: Mapping[str, str],
    secret_key: str,
    *,
    now: float | None = None,
    trusted_roots: Sequence[_signing.PlatformRoot] = _signing.PINNED_PLATFORM_ROOTS,
) -> WebhookDelivery:
    """Check that the platform signed one webhook delivery for this backend.

    This is the low-level check, for a receiver you mount yourself. The
    middleware already answers ``/_fs/webhooks`` and calls the handlers
    registered with :meth:`Client.on`. It makes no network call, and it does
    not compare the business or the environment with your own: both are on
    the result.

    Args:
        body: The raw request body, exactly as received.
        headers: The request headers. Names are matched without regard to
            case.
        secret_key: The backend's secret key. A delivery is accepted only
            when the platform signed it for this key.
        now: The current time as seconds since the epoch. Defaults to the
            system clock.
        trusted_roots: The platform roots to trust. Only a test passes its
            own.

    Raises:
        WebhookVerificationError: The delivery is not authentic, not for this
            key or not recent.
        ConfigurationError: ``secret_key`` is not a backend secret key.
    """
    if not isinstance(secret_key, str) or not _wire.is_secret_key(secret_key):
        raise ConfigurationError("secret_key must be this backend's secret key")
    raw = body
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if now is None:
        now = time.time()
    delivery, _ = check_delivery(
        bytes(raw),
        lower(headers),
        key_id=_signing.secret_key_id(secret_key),
        roots=trusted_roots,
        now=now,
    )
    return delivery
