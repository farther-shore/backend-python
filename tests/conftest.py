from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from farthershore_backend import Client, HTTPRequest, HTTPResponse, IncomingRequest, _wire
from farthershore_backend.testing import Caller, FakePlatform, member

DATA = Path(__file__).parent / "data"


def load(name: str) -> Any:
    return json.loads((DATA / name).read_text())


def public_key(encoded: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(_wire.decode_base64url(encoded))


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _changed(body: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge changes into a platform answer. ``...`` removes a key."""
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(body.get(key), dict):
            body[key] = _changed(dict(body[key]), value)
        else:
            body[key] = value
    return {key: value for key, value in body.items() if value is not ...}


class Platform(FakePlatform):
    """A fake platform whose configuration and failures a test can change."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.bodies: dict[str, list[Any]] = {}
        self.overrides: dict[str, Any] = {}
        # Applied to the answer for an exact target, after it was narrowed.
        self.overrides_exact: dict[str, Any] = {}
        self.fail: dict[str, HTTPResponse | Exception] = {}

    def _bootstrap(self) -> dict[str, Any]:
        return _changed(super()._bootstrap(), self.overrides)

    def _answer_bootstrap(self, body: bytes) -> HTTPResponse:
        answer = super()._answer_bootstrap(body)
        if not self.overrides_exact:
            return answer
        changed = _changed(json.loads(answer.body), self.overrides_exact)
        return HTTPResponse(status=answer.status, body=json.dumps(changed).encode())

    def client(self, **options: Any) -> Client:
        """Like FakePlatform.client, and takes a test clock as ``_now`` and ``_sleep``."""
        now = options.pop("_now", None)
        sleep = options.pop("_sleep", None)
        if now is None and sleep is None:
            return super().client(**options)
        settings: dict[str, Any] = {
            "secret_key": self.secret_key,
            "api_url": self.url,
            "http_client": self.transport,
            "trusted_roots": self.trusted_roots,
        }
        settings.update(options)
        return Client._with_clock(now=now or time.time, sleep=sleep or time.sleep, **settings)

    def transport(self, request: HTTPRequest) -> HTTPResponse:
        path = "/" + request.url.split("/", 3)[3]
        self.calls.append(path)
        if request.body:
            self.bodies.setdefault(path, []).append(json.loads(request.body))
        failure = self.fail.get(path)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        return super().transport(request)

    def count(self, path: str) -> int:
        return self.calls.count(path)

    def request(
        self,
        method: str = "POST",
        target: str = "/v1/echo",
        *,
        body: bytes = b"",
        content_type: str | None = None,
        caller: Caller | None = None,
        clock: Clock | None = None,
        **sign: Any,
    ) -> IncomingRequest:
        if clock is not None:
            sign.setdefault("at", clock.now)
        headers = self.sign(
            method, target, body=body, content_type=content_type, caller=caller, **sign
        )
        if content_type:
            headers["content-type"] = content_type
        path, _, query = target.partition("?")
        return IncomingRequest(
            method=method, path=path, raw_query=query, headers=headers, body=body
        )


CALLER = member("org-1", "user-1", "reports:read")


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def platform() -> Platform:
    return Platform()


@pytest.fixture
def client(platform: Platform, clock: Clock) -> Client:
    return platform.client(_now=clock, _sleep=lambda seconds: None)


@pytest.fixture(autouse=True)
def quiet_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL, logger="farthershore_backend")


class Collected(logging.Handler):
    """Keeps each logged message in a list a test can compare."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def warnings(caplog: pytest.LogCaptureFixture) -> Iterator[list[str]]:
    """The warnings the SDK logged, as a list that grows while the test runs."""
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    collected = Collected()
    logger = logging.getLogger("farthershore_backend")
    logger.addHandler(collected)
    yield collected.messages
    logger.removeHandler(collected)
