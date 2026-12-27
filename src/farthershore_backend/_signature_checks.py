"""Proving a request's signature from its headers, before its body is read."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Sequence
from dataclasses import replace

from . import _signing, _verify
from ._base_path import without_base_path
from ._errors import FartherShoreError
from ._platform import BootstrapClient, WouldBlock
from ._verify import IncomingRequest, SignatureProof


class SignatureChecks:
    """The part of :class:`Client` that proves a signature ahead of the body."""

    _base_path: str
    _bootstrap: BootstrapClient
    _key_id: str
    _roots: Sequence[_signing.PlatformRoot]
    _now: Callable[[], float]
    _warming: dict[asyncio.AbstractEventLoop, asyncio.Future[None]]

    def check_signature(self, request: IncomingRequest) -> SignatureProof:
        """Prove, from the headers alone, that the gateway signed a request.

        It checks the certificate, the signature, its age and that it was
        signed for this client's key and business. It reads no body
        (``request.body`` is not looked at), so an adapter calls it before
        buffering one: a sender with no valid signature then costs nothing
        but its headers. Pass the result as ``proof`` to
        :meth:`verify_request` with the same request and its body, which
        does not repeat the work done here.

        Raises:
            FartherShoreError: The request is refused. ``code`` says why.
        """
        return self._prove(self._public(request), blocking=True)

    async def check_signature_async(self, request: IncomingRequest) -> SignatureProof:
        """Like :meth:`check_signature`, without blocking the event loop."""
        request = self._public(request)
        try:
            return self._prove(request, blocking=False)
        except WouldBlock:
            await self._warm()
        try:
            return self._prove(request, blocking=False)
        except WouldBlock:
            return await asyncio.to_thread(self._prove, request, True)

    def _prove(self, request: IncomingRequest, blocking: bool) -> SignatureProof:
        # Refuse malformed platform headers before loading configuration.
        signed = _verify.read_headers(request.headers)
        config = self._bootstrap.get(blocking=blocking)
        _verify.prove(
            request, signed, config=config, key_id=self._key_id, roots=self._roots, now=self._now()
        )
        return SignatureProof(self, request.method, request.path, request.raw_query, signed)

    async def _warm(self) -> None:
        """Load the configuration once for every request waiting on it."""
        loop = asyncio.get_running_loop()
        warming = self._warming.get(loop)
        if warming is None:

            def load() -> None:
                # A failure is reported by the check that follows, per request.
                with contextlib.suppress(FartherShoreError):
                    self._bootstrap.get()

            warming = loop.run_in_executor(None, load)
            self._warming[loop] = warming
            warming.add_done_callback(lambda _: self._warming.pop(loop, None))
        await asyncio.shield(warming)

    def _public(self, request: IncomingRequest) -> IncomingRequest:
        """Describe the request by the path the gateway signed."""
        return replace(request, path=without_base_path(self._base_path, request.path))
