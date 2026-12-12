"""Analytics survive each framework's real response-header mapping."""

import json
import logging
from typing import Any

import pytest

from analytics_adapter_exercise import FRAMEWORKS, exercise_adapter
from farthershore_backend import Context, _wire
from farthershore_backend.testing import FakePlatform


@pytest.fixture
def cost_on_report(monkeypatch: Any, request: Any) -> None:
    original = Context.report

    def report(ctx: Context, *usage: Any) -> Any:
        ctx._cost(
            "inference.tokens", model="Café 東京 😀", quantities={"tokens": 1}, dedupe_key="adapter"
        )
        if not request.param:
            return original(ctx, *usage)
        return None

    monkeypatch.setattr(Context, "report", report)


def check(headers: Any, secret: str) -> None:
    text = headers["x-fs-metering"]
    assert all(ord(char) <= 126 for char in text)
    payload = json.loads(text)
    assert payload["costsVersion"] == 1
    assert payload["costs"][0]["model"] == "Café 東京 😀"
    assert payload["costs"][0]["quantities"] == {"tokens": 1}
    assert payload["measurements"][0]["values"] == {"calls": 1}
    assert headers["x-fs-metering-sig"] == _wire.hmac_base64url(text.encode(), secret)


@pytest.mark.parametrize("cost_on_report", [False, True], indirect=True)
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_product_costs_adapter_round_trip(
    framework: str, cost_on_report: Any, request: Any, caplog: Any
) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    analytics_only = request.node.callspec.params["cost_on_report"]

    def check_response(headers: Any, secret: str) -> None:
        if analytics_only:
            assert "x-fs-metering" not in headers
        else:
            check(headers, secret)

    platform = FakePlatform()
    fs = platform.client()
    try:
        exercise_adapter(framework, platform, fs, check_response)
        assert platform.reports == []
        expected_warnings = []
        if analytics_only:
            expected_warnings.append(
                "analytics costs were not sent: use events.sign and events.send "
                "for responses without in-band usage."
            )
        assert caplog.messages == expected_warnings
    finally:
        fs.close()
