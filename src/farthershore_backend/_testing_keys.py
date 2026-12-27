"""The signing keys of a fake platform: a root of its own, and the keys it certifies."""

from __future__ import annotations

import hashlib
import os

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import _names, _signing, _wire

_ROOT_KID = "fake-platform-root"
# Certificates last days, as the platform's do, so a request signed an hour ago
# is refused for its own age.
_CERTIFICATE_BEFORE = 60 * 60
_CERTIFICATE_AFTER = 6 * 24 * 60 * 60


def issue_certificate(certificate: _signing.Certificate, root: Ed25519PrivateKey) -> str:
    """Sign a certificate the way the platform does."""
    text = certificate.text()
    return f"{_wire.encode_base64url(text.encode())}.{_wire.sign(text, root)}"


def public_text(key: Ed25519PrivateKey) -> str:
    return _wire.encode_base64url(key.public_key().public_bytes_raw())


class PlatformKeys:
    """Signs what the platform signs. The same seed always gives the same keys."""

    def __init__(self, seed: bytes | None) -> None:
        if seed is None:
            seed = os.urandom(32)

        def derived(use: str) -> Ed25519PrivateKey:
            digest = hashlib.sha256(seed + use.encode()).digest()
            return Ed25519PrivateKey.from_private_bytes(digest)

        self._root = derived("root")
        self._signers = {purpose: derived(purpose.value) for purpose in _signing.Purpose}
        self.root = _signing.PlatformRoot(kid=_ROOT_KID, public_key=public_text(self._root))

    def sign(
        self, claims: _signing.RequestClaims | _signing.WebhookClaims, header: str
    ) -> dict[str, str]:
        """Return the signature under ``header``, with its certificate and key ids."""
        signer = self._signers[claims.purpose]
        kid = f"fake-platform-{claims.purpose.value}"
        certificate = _signing.Certificate(
            purpose=claims.purpose.value,
            kid=kid,
            public_key=public_text(signer),
            not_before=max(0, claims.timestamp - _CERTIFICATE_BEFORE),
            not_after=claims.timestamp + _CERTIFICATE_AFTER,
            root_kid=_ROOT_KID,
        )
        return {
            header: _wire.sign(claims.canonical(kid), signer),
            _names.HEADER_CERTIFICATE: issue_certificate(certificate, self._root),
            _names.HEADER_KEY_IDS: _signing.join_key_ids(claims.key_ids),
        }
