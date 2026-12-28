"""Legacy capability claims never authorize analytics-only metering (R10-3)."""

import logging
from typing import Any

import pytest

from analytics_adapter_exercise import FRAMEWORKS, exercise_adapter
from conftest import CALLER
from farthershore_backend import Context, IncomingRequest
from farthershore_backend.adapter import ResponseState
from farthershore_backend.testing import Caller, FakePlatform
from test_frameworks import BODY

LEGACY = Caller(
    {**CALLER.claims, "capabilities": ["events-v1", "costs-v1"], "futureClaim": {"v": 1}}
)
# Each event goes on its own call; costs have no such call and are dropped.
WARNINGS = [
    "analytics costs were not sent: use events.sign and events.send "
    "for responses without in-band usage.",
]
TRACKED = ["report.exported", "report.exported"]


def analytics(ctx: Context) -> None:
    # Verification retains extra claims for inspection but gives them no semantics.
    assert ctx.principal is not None
    assert ctx.signed_context is not None
    assert ctx.signed_context.claims["capabilities"] == ["events-v1", "costs-v1"]
    assert ctx.signed_context.claims["futureClaim"] == {"v": 1}
    for _ in range(2):
        ctx.track("report.exported")
        ctx._cost("inference.tokens", quantities={"tokens": 1})


def no_metering(headers: Any) -> None:
    assert "x-fs-metering" not in headers
    assert "x-fs-metering-token" not in headers


def test_legacy_analytics_claim_verified_core(caplog: Any) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    platform = FakePlatform()
    with platform.client() as fs:
        state = ResponseState()
        ctx = fs.verify_request(
            IncomingRequest(
                method="POST",
                path="/v1/echo",
                body=BODY,
                headers=platform.sign("POST", "/v1/echo", body=BODY, caller=LEGACY),
                response=state,
            )
        )
        analytics(ctx)
        no_metering(state.start())
        ctx.finish()
        ctx.finish()
        assert fs.flush(5)
        assert caplog.messages == WARNINGS
        assert ctx._reporter._analytics.costs == []
        assert platform.reports == []
        assert [event.name for event in platform.tracked] == TRACKED


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_legacy_analytics_claim_verified_adapter(
    framework: str, monkeypatch: Any, caplog: Any
) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    seen: list[Context] = []

    def report(ctx: Context, *usage: Any) -> None:
        analytics(ctx)
        seen.append(ctx)

    monkeypatch.setattr(Context, "report", report)
    platform = FakePlatform()
    original_sign = platform.sign

    def sign(*args: Any, **options: Any) -> dict[str, str]:
        options["caller"] = LEGACY
        return original_sign(*args, **options)

    monkeypatch.setattr(platform, "sign", sign)

    fs = platform.client()
    try:
        exercise_adapter(framework, platform, fs, lambda headers, _secret: no_metering(headers))
        assert platform.reports == []
        assert len(seen) == 1
        # Each adapter has already finished; repeating finish must not warn again.
        seen[0].finish()
        seen[0].finish()
        assert seen[0]._reporter._analytics.costs == []
        assert fs.flush(5)
        assert caplog.messages == WARNINGS
        assert [event.name for event in platform.tracked] == TRACKED
    finally:
        fs.close()
