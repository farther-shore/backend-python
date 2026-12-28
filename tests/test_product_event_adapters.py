"""An event is sent on its own call behind each framework's real adapter."""

import json
import logging
from typing import Any

import pytest

from analytics_adapter_exercise import FRAMEWORKS, exercise_adapter
from farthershore_backend import Context, _wire
from farthershore_backend.testing import FakePlatform


@pytest.fixture
def track_on_report(monkeypatch: Any, request: Any) -> None:
    original = Context.report

    def report(ctx: Context, *usage: Any) -> Any:
        ctx.track("report.exported", {"title": "Café 東京 😀"}, dedupe_key="adapter")
        if not request.param:
            return original(ctx, *usage)
        return None

    monkeypatch.setattr(Context, "report", report)


def check(headers: Any, secret: str) -> None:
    text = headers["x-fs-metering"]
    payload = json.loads(text)
    # The response carries the usage and nothing of the event.
    assert "events" not in payload and "eventsVersion" not in payload
    assert payload["measurements"][0]["values"] == {"calls": 1}
    assert headers["x-fs-metering-sig"] == _wire.hmac_base64url(text.encode(), secret)


@pytest.mark.parametrize("track_on_report", [False, True], indirect=True)
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_product_events_adapter_round_trip(
    framework: str, track_on_report: Any, request: Any, caplog: Any
) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    analytics_only = request.node.callspec.params["track_on_report"]

    def check_response(headers: Any, secret: str) -> None:
        if analytics_only:
            assert "x-fs-metering" not in headers
        else:
            check(headers, secret)

    platform = FakePlatform()
    fs = platform.client()
    try:
        exercise_adapter(framework, platform, fs, check_response)
        assert fs.flush(5)
        assert platform.reports == []
        # With usage on the response or without, the event went on its own call.
        assert [(event.name, event.properties) for event in platform.tracked] == [
            ("report.exported", {"title": "Café 東京 😀"})
        ]
        assert caplog.messages == []
    finally:
        fs.close()
