"""The signature on every request and webhook the platform sends.

A platform root, pinned in this package, signs a short-lived certificate for
a signing key. That key signs a text made of one ``name:value`` line per
signed fact. Verifying one needs no network call and no shared secret: the
certificate travels with the request, and the text names the secret keys the
request is for.
"""

from __future__ import annotations

import enum
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, Final
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import _wire
from ._vocabulary import ErrorCode, SignatureRefusalReason

_REQUEST_VERSION: Final = 2
_WEBHOOK_VERSION: Final = 2
_CERTIFICATE_VERSION: Final = "1"
_CERTIFICATE_MAX_LIFETIME: Final = 7 * 24 * 60 * 60
_CERTIFICATE_LINES: Final = (
    "fs-certificate:",
    "purpose:",
    "kid:",
    "public-key:",
    "not-before:",
    "not-after:",
    "root-kid:",
)
_MAX_KEY_IDS: Final = 16
_PUBLIC_KEY_BYTES: Final = 32
_MAX_INTEGER: Final = 2**53 - 1

_KID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_KEY_ID = re.compile(r"[0-9a-f]{64}")
_INTEGER = re.compile(r"0|[1-9][0-9]{0,15}")
_LINE_BREAK = re.compile(r"[\r\n]")
# Printable ASCII without a space or a backslash. Python's URL parser drops
# some of the rest silently, so the address it reads is not the one signed.
_URL = re.compile(r"[!-\[\]-~]+")


class Purpose(enum.Enum):
    """What a certified key may sign."""

    REQUEST = "request"
    WEBHOOK = "webhook"


@dataclass(frozen=True)
class PlatformRoot:
    """A public key that vouches for the platform's signing keys.

    Attributes:
        kid: The root's id.
        public_key: Its raw Ed25519 public key, as unpadded base64url.
    """

    kid: str
    public_key: str


PINNED_PLATFORM_ROOTS: Final[tuple[PlatformRoot, ...]] = (
    PlatformRoot("fs-root-stage-2026-12", "qygQSHAWRw1lxvX8oRPrCieBG4keLYDli3yX2kHaJwY"),
    PlatformRoot("fs-root-stage-2027-06b", "kUuGifxUkUHkIFQsAP1vAnw8MtAcgy6yCgFjLL4lOB4"),
    PlatformRoot("fs-root-prod-2026-12", "T6ndL57lFfeElh6oKqyO2fRatuE5nCfmykE5or7S5So"),
    PlatformRoot("fs-root-prod-2027-06b", "mh5YApC2qdNFx1HVXSvJ4FeJdbYxWimBVU_jiNlE9H8"),
)
"""The platform roots this release trusts: the current one and the next, for each platform."""


class SignatureRefused(Exception):
    """A signature that does not hold, and the code it is refused with.

    ``reason`` is set only where it says more than the code.
    """

    def __init__(
        self, code: ErrorCode, message: str, reason: SignatureRefusalReason | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason


def secret_key_id(secret_key: str) -> str:
    """Return the id the platform signs for when a request is for this secret key."""
    return hashlib.sha256(secret_key.encode("utf-8")).hexdigest()


def parse_integer(text: str) -> int:
    """Read a whole number written the one way the platform writes it.

    Raises:
        ValueError: It is written any other way.
    """
    if not _INTEGER.fullmatch(text) or int(text) > _MAX_INTEGER:
        raise ValueError("not a canonical integer")
    return int(text)


def parse_key_ids(text: str) -> tuple[str, ...]:
    """Read the list of secret key ids a request is signed for.

    Raises:
        ValueError: The list is not sorted, unique and well formed.
    """
    ids = tuple(text.split(","))
    if (
        len(ids) > _MAX_KEY_IDS
        or any(not _KEY_ID.fullmatch(item) for item in ids)
        or list(ids) != sorted(set(ids))
    ):
        raise ValueError("not a canonical list of key ids")
    return ids


def join_key_ids(ids: Sequence[str]) -> str:
    """Write a list of secret key ids the one way the platform writes it.

    Raises:
        ValueError: An id is malformed or repeated, or there are too many.
    """
    text = ",".join(sorted(ids))
    parse_key_ids(text)
    return text


def check_report_url(address: str) -> None:
    """Refuse an address usage must not be sent to.

    Raises:
        ValueError: It is not an https address without user info.
    """
    if not _URL.fullmatch(address):
        raise ValueError("not a URL")
    parts = urlsplit(address)
    # Reading the port checks it.
    _ = parts.port
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise ValueError("not an https address without user info")


def _lines(fields: Sequence[tuple[str, str]]) -> str:
    for label, value in fields:
        if _LINE_BREAK.search(value):
            raise ValueError(f"{label} the value contains a line break")
    return "\n".join(label + value for label, value in fields)


@dataclass(frozen=True)
class RequestClaims:
    """Everything the gateway signs about one request."""

    purpose: ClassVar[Purpose] = Purpose.REQUEST

    method: str
    path: str
    query: str
    body_hash: str
    request_id: str
    timestamp: int
    business_id: str
    backend_id: str
    environment_id: str
    environment_epoch: int
    route_id: str
    policy_version: str
    context_hash: str
    key_ids: tuple[str, ...]
    report_url: str

    def canonical(self, kid: str) -> str:
        """Return the exact text the key ``kid`` signs."""
        if self.environment_epoch < 1 or self.timestamp < 0:
            raise ValueError("a signed number is out of range")
        check_report_url(self.report_url)
        return _lines(
            (
                ("fs-request:", str(_REQUEST_VERSION)),
                ("method:", self.method.upper()),
                ("path:", self.path),
                ("query:", self.query),
                ("body-hash:", self.body_hash),
                ("request-id:", self.request_id),
                ("timestamp:", str(self.timestamp)),
                ("business-id:", self.business_id),
                ("backend-id:", self.backend_id),
                ("environment-id:", self.environment_id),
                ("environment-epoch:", str(self.environment_epoch)),
                ("route-id:", self.route_id),
                ("policy-version:", self.policy_version),
                ("context-hash:", self.context_hash),
                ("key-ids:", join_key_ids(self.key_ids)),
                ("report-url:", self.report_url),
                ("certificate-kid:", kid),
            )
        )


@dataclass(frozen=True)
class WebhookClaims:
    """Everything the platform signs about one webhook delivery."""

    purpose: ClassVar[Purpose] = Purpose.WEBHOOK

    webhook_id: str
    timestamp: int
    business_id: str
    environment_id: str
    event_type: str
    body_hash: str
    key_ids: tuple[str, ...]

    def canonical(self, kid: str) -> str:
        """Return the exact text the key ``kid`` signs."""
        return _lines(
            (
                ("fs-webhook:", str(_WEBHOOK_VERSION)),
                ("webhook-id:", self.webhook_id),
                ("timestamp:", str(self.timestamp)),
                ("business-id:", self.business_id),
                ("environment-id:", self.environment_id),
                ("event-type:", self.event_type),
                ("body-hash:", self.body_hash),
                ("key-ids:", join_key_ids(self.key_ids)),
                ("certificate-kid:", kid),
            )
        )


@dataclass(frozen=True)
class Certificate:
    """A root's statement that a key may sign for one purpose, for a while."""

    purpose: str
    kid: str
    public_key: str
    not_before: int
    not_after: int
    root_kid: str

    def text(self) -> str:
        """Return the exact text the root signs."""
        values = (
            _CERTIFICATE_VERSION,
            self.purpose,
            self.kid,
            self.public_key,
            str(self.not_before),
            str(self.not_after),
            self.root_kid,
        )
        return _lines(tuple(zip(_CERTIFICATE_LINES, values, strict=True)))


def _parse_certificate(encoded: str) -> tuple[Certificate, str, str]:
    """Return a certificate, the text its root signed, and that signature."""
    encoded_text, separator, signature = encoded.partition(".")
    if not separator:
        raise ValueError("not a certificate")
    text = _wire.decode_base64url(encoded_text).decode("utf-8")
    values: list[str] = []
    # Not splitlines, which also splits on characters other than a line feed.
    lines = text.split("\n")
    if len(lines) != len(_CERTIFICATE_LINES) or "\r" in text:
        raise ValueError("not a certificate")
    for label, line in zip(_CERTIFICATE_LINES, lines, strict=True):
        if not line.startswith(label):
            raise ValueError("not a certificate")
        values.append(line[len(label) :])
    version, purpose, kid, public_key, not_before, not_after, root_kid = values
    if version != _CERTIFICATE_VERSION or not _KID.fullmatch(kid) or not _KID.fullmatch(root_kid):
        raise ValueError("not a certificate")
    certificate = Certificate(
        purpose=purpose,
        kid=kid,
        public_key=public_key,
        not_before=parse_integer(not_before),
        not_after=parse_integer(not_after),
        root_kid=root_kid,
    )
    return certificate, text, signature


def _public_key(encoded: str) -> Ed25519PublicKey:
    raw = _wire.decode_base64url(encoded)
    if len(raw) != _PUBLIC_KEY_BYTES:
        raise ValueError("not an Ed25519 public key")
    return Ed25519PublicKey.from_public_bytes(raw)


def check_root(root: PlatformRoot) -> None:
    """Refuse a root that could never verify a certificate.

    Raises:
        ValueError: Its id or its key is malformed.
    """
    if not _KID.fullmatch(root.kid):
        raise ValueError("not a root id")
    _public_key(root.public_key)


def _certified_key(
    encoded: str, purpose: Purpose, roots: Sequence[PlatformRoot], now: float
) -> tuple[str, Ed25519PublicKey]:
    """Return the id and key a certificate vouches for."""
    invalid = SignatureRefused(
        ErrorCode.BAD_SIGNATURE,
        "the platform certificate is malformed, forged or not for this use",
        SignatureRefusalReason.CERTIFICATE_INVALID,
    )
    try:
        certificate, text, signature = _parse_certificate(encoded)
    except ValueError:
        raise invalid from None
    root = next((root for root in roots if root.kid == certificate.root_kid), None)
    if root is None:
        raise SignatureRefused(
            ErrorCode.BAD_SIGNATURE,
            "the platform certificate is under a root this release does not trust; "
            "upgrade farthershore-backend",
            SignatureRefusalReason.UNKNOWN_PLATFORM_ROOT,
        )
    try:
        signed = _wire.verify(text, signature, _public_key(root.public_key))
        key = _public_key(certificate.public_key)
    except ValueError:
        raise invalid from None
    if not signed or certificate.purpose != purpose.value:
        raise invalid
    lifetime = certificate.not_after - certificate.not_before
    if not 0 < lifetime <= _CERTIFICATE_MAX_LIFETIME:
        raise _certificate_expired()
    _check_certificate_dates(certificate, now)
    return certificate.kid, key


def _certificate_expired() -> SignatureRefused:
    return SignatureRefused(
        ErrorCode.EXPIRED_SIGNATURE,
        "the platform certificate is outside its validity; check this machine's clock",
        SignatureRefusalReason.CERTIFICATE_EXPIRED,
    )


def _check_certificate_dates(certificate: Certificate, now: float) -> None:
    if (
        now < certificate.not_before - _wire.CLOCK_SKEW_SECONDS
        or now > certificate.not_after + _wire.CLOCK_SKEW_SECONDS
    ):
        raise _certificate_expired()


def _check_window(timestamp: int, now: float) -> None:
    # A fraction of a second counts. Dropping it would accept a request for
    # longer than its id is remembered.
    age = now - timestamp
    if (
        not -_wire.CLOCK_SKEW_SECONDS
        <= age
        <= (_wire.SIGNATURE_WINDOW_SECONDS + _wire.CLOCK_SKEW_SECONDS)
    ):
        raise SignatureRefused(
            ErrorCode.EXPIRED_SIGNATURE,
            f"the signed timestamp is outside the {_wire.SIGNATURE_WINDOW_SECONDS}-second window",
        )


def check_still_current(certificate: str, timestamp: int, now: float) -> None:
    """Read both clocks again for a request whose signature is already proven.

    A body can take longer to arrive than the window lasts, and a request id
    is remembered only that long.

    Raises:
        SignatureRefused: The certificate or the signature has gone stale.
    """
    try:
        parsed, _, _ = _parse_certificate(certificate)
    except ValueError:
        raise SignatureRefused(
            ErrorCode.BAD_SIGNATURE,
            "the platform certificate is malformed, forged or not for this use",
            SignatureRefusalReason.CERTIFICATE_INVALID,
        ) from None
    _check_certificate_dates(parsed, now)
    _check_window(timestamp, now)


BODY_HASH_MISMATCH_MESSAGE = "the body does not match the hash that was signed"


def verify_signed(
    claims: RequestClaims | WebhookClaims,
    *,
    certificate: str,
    signature: str,
    body_hash: str,
    key_id: str,
    roots: Sequence[PlatformRoot],
    now: float,
) -> None:
    """Check that the platform signed these claims, recently, for this secret key.

    Args:
        claims: What the request or delivery says about itself.
        certificate: The certificate sent with it.
        signature: The signature sent with it.
        body_hash: The hash of the body that really arrived.
        key_id: This process's own key id, from :func:`secret_key_id`.
        roots: The roots to trust.
        now: The current time as seconds since the epoch.

    Raises:
        SignatureRefused: One of those does not hold.
    """
    kid, key = _certified_key(certificate, claims.purpose, roots, now)
    try:
        valid = _wire.verify(claims.canonical(kid), signature, key)
    except ValueError:
        # Text the platform could never have signed, or not a signature.
        valid = False
    if not valid:
        raise SignatureRefused(ErrorCode.BAD_SIGNATURE, "signature verification failed")
    _check_window(claims.timestamp, now)
    if claims.body_hash != body_hash:
        raise SignatureRefused(ErrorCode.BODY_HASH_MISMATCH, BODY_HASH_MISMATCH_MESSAGE)
    if key_id not in claims.key_ids:
        raise SignatureRefused(
            ErrorCode.UNKNOWN_KEY_ID,
            "this backend's secret key is not one the platform signed for; "
            "check that the secret key is current",
            SignatureRefusalReason.KEY_NOT_AUTHORIZED,
        )
