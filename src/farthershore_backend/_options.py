"""Checking the options a client is created with."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from . import _signing, _wire
from ._errors import ConfigurationError, FartherShoreError
from ._vocabulary import SECRET_KEY_ENV, ErrorCode


def check_options(
    *,
    secret_key: object,
    api_url: object,
    nonce_store: object,
    instance_id: object,
    logger: object,
    http_client: object,
    trusted_roots: object,
) -> None:
    """Refuse options a client cannot work with, before it is built."""
    if not isinstance(secret_key, str):
        raise ConfigurationError("secret_key must be a string")
    if not secret_key:
        raise FartherShoreError(
            ErrorCode.MISSING_TOKEN,
            f"pass secret_key, or set the {SECRET_KEY_ENV} environment variable",
        )
    if not _wire.is_secret_key(secret_key):
        raise FartherShoreError(
            ErrorCode.INVALID_TOKEN,
            f"the secret key must start with {_wire.LIVE_KEY_PREFIX} or {_wire.TEST_KEY_PREFIX}",
        )
    if not isinstance(api_url, str) or not api_url.startswith(("https://", "http://")):
        raise ConfigurationError("api_url must be an http:// or https:// URL")
    if nonce_store is not None and not callable(getattr(nonce_store, "check_and_remember", None)):
        raise ConfigurationError("nonce_store must have a check_and_remember(request_id) method")
    if instance_id is not None and not isinstance(instance_id, str):
        raise ConfigurationError("instance_id must be a string")
    if logger is not None and not isinstance(logger, logging.Logger):
        raise ConfigurationError("logger must be a logging.Logger")
    if http_client is not None and not callable(http_client):
        raise ConfigurationError("http_client must be a callable that takes an HTTPRequest")
    if trusted_roots is not None:
        _check_roots(trusted_roots)


def _check_roots(roots: object) -> None:
    if not isinstance(roots, Sequence) or not roots:
        raise ConfigurationError("trusted_roots must list at least one PlatformRoot")
    for root in roots:
        if not isinstance(root, _signing.PlatformRoot):
            raise ConfigurationError("trusted_roots must list PlatformRoot values")
        try:
            _signing.check_root(root)
        except (TypeError, ValueError):
            raise ConfigurationError("a trusted root has a malformed id or public key") from None
