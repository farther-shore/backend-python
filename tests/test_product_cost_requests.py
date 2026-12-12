"""Request cost accumulation, independent gates and usage custody."""

import json
import logging
from dataclasses import replace
from typing import Any

import pytest

from conftest import CALLER, load
from farthershore_backend import Usage, _wire
from farthershore_backend._product_costs import ProductCostError
from farthershore_backend._vocabulary import ProductCostErrorCode
from farthershore_backend.adapter import ResponseState
from test_usage import verified

WARNING = (
    "analytics costs were not sent: use events.sign and events.send "
    "for responses without in-band usage."
)


def context(platform: Any, client: Any, clock: Any) -> Any:
    state = ResponseState()
    request = platform.request(caller=CALLER, clock=clock)
    return client.verify_request(replace(request, response=state)), state


def test_costs_only_preserves_post_stream_delivery(
    platform: Any, client: Any, clock: Any, caplog: Any
) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    ctx, state = context(platform, client, clock)
    ctx._cost("a", quantities={"tokens": 1})
    assert state.start() == {}
    ctx.finish()
    ctx.finish()
    assert ctx.report(Usage(meter="calls", values={"calls": 3})).transport == "post_stream"
    assert len(platform.reports) == 1
    assert caplog.messages == [WARNING]
    with pytest.raises(ProductCostError, match=r"events\.sign"):
        ctx._cost("a", quantities={"tokens": 1})


def test_pending_costs_ride_later_usage_and_every_stamp_resends_all(
    platform: Any, client: Any, clock: Any, caplog: Any
) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    ctx, state = verified(platform, client, clock)
    quantities = {"tokens": 2}
    ctx._cost("inference.tokens", quantities=quantities, model="Café 東京 😀", dedupe_key="retry")
    quantities["tokens"] = 999
    assert state._pending == {}
    ctx._track("a")
    ctx.report(Usage(meter="calls", values={"calls": 3}))
    ctx._cost("inference.tokens", quantities={"tokens": 1}, dedupe_key="retry")
    ctx._track("b")
    ctx.report(Usage(meter="calls", values={"calls": 2}))
    headers = state.start()
    payload = json.loads(headers["x-fs-metering"])
    assert payload["measurements"] == [{"meter": "calls", "values": {"calls": 5}}]
    assert [event["name"] for event in payload["events"]] == ["a", "b"]
    assert len(payload["costs"]) == 2
    assert payload["costs"][0]["quantities"] == {"tokens": 2}
    assert payload["costs"][0]["id"] == payload["costs"][1]["id"]
    assert payload["costs"][0]["model"] == "Café 東京 😀"
    assert headers["x-fs-metering-sig"] == _wire.hmac_base64url(
        headers["x-fs-metering"].encode(), platform.secret_key
    )
    ctx.finish()
    assert caplog.messages == []
    with pytest.raises(ProductCostError, match="headers are closed"):
        ctx._cost("a", quantities={"tokens": 1})


def test_cost_count_boundary_and_atomic_failure(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    for _ in range(20):
        ctx._cost("a", quantities={"tokens": 1})
    with pytest.raises(ProductCostError) as error:
        ctx._cost("a", quantities={"tokens": 1})
    assert error.value.code == ProductCostErrorCode.TOO_MANY_COSTS
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    assert len(json.loads(state.start()["x-fs-metering"])["costs"]) == 20


def test_cost_byte_boundary_and_atomic_failure(platform: Any, client: Any, clock: Any) -> None:
    case = next(c for c in load("product-costs.json")["cases"] if c["name"] == "bytes-4096")
    ctx, state = verified(platform, client, clock)
    for cost in case["input"]["costs"]:
        ctx._cost(
            cost["category"],
            **{key: value for key, value in cost.items() if key not in {"id", "category"}},
        )
    with pytest.raises(ProductCostError) as error:
        ctx._cost("a", quantities={"tokens": 1})
    assert error.value.code == ProductCostErrorCode.COSTS_TOO_LARGE
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    from farthershore_backend._product_events import size

    assert size(json.loads(state.start()["x-fs-metering"])["costs"]) == 4096


def test_costs_discard_and_no_response(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    ctx._cost("a", quantities={"tokens": 1})
    ctx.discard()
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    assert "costs" not in json.loads(state.start()["x-fs-metering"])
    ctx, _ = verified(platform, client, clock, response=None)
    with pytest.raises(ProductCostError, match=r"events\.sign"):
        ctx._cost("a", quantities={"tokens": 1})


def test_cost_warning_logger_failure_does_not_break_response(
    platform: Any, client: Any, clock: Any, monkeypatch: Any
) -> None:
    def fail(message: str) -> None:
        raise RuntimeError("logger failed")

    monkeypatch.setattr(client._logger, "warning", fail)
    ctx, state = verified(platform, client, clock)
    ctx._cost("a", quantities={"tokens": 1})
    state.start()
    ctx.finish()
    ctx.finish()


def test_cost_post_stream_matches_usage_only_baseline(
    platform: Any, client: Any, clock: Any
) -> None:
    for with_cost in [False, True]:
        ctx, state = context(platform, client, clock)
        if with_cost:
            ctx._cost("a", quantities={"tokens": 3})
        state.start()
        ctx.report(Usage(meter="calls", values={"calls": 3}))
        ctx.finish()
    assert len(platform.reports) == 2
    assert platform.reports[0].usage == platform.reports[1].usage
    assert platform.reports[0].units_consumed == platform.reports[1].units_consumed


def test_cost_failed_sink_is_atomic_and_does_not_poison_next_stamp(
    platform: Any, client: Any, clock: Any, monkeypatch: Any
) -> None:
    ctx, state = context(platform, client, clock)
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    original = state.set
    monkeypatch.setattr(state, "set", lambda headers: False)
    with pytest.raises(ProductCostError) as error:
        ctx._cost("a", quantities={"tokens": 1})
    assert error.value.code == ProductCostErrorCode.INVALID_BATCH
    assert ctx._reporter._analytics.costs == []
    monkeypatch.setattr(state, "set", original)
    ctx._cost("b", quantities={"tokens": 2})
    payload = json.loads(state.start()["x-fs-metering"])
    assert [cost["category"] for cost in payload["costs"]] == ["b"]


@pytest.mark.parametrize("kind", ["events", "costs"])
def test_finish_settles_pending_analytics_before_a_concurrent_report_stamps(
    platform: Any, client: Any, clock: Any, caplog: Any, kind: str
) -> None:
    import threading

    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    ctx, state = context(platform, client, clock)
    name = "warn_costs"
    if kind == "events":
        ctx._track("first")
        name = "warn_unsent"
    else:
        ctx._cost("first", quantities={"tokens": 1})
    analytics = ctx._reporter._analytics
    original = getattr(analytics, name)
    racer = threading.Thread(target=lambda: ctx.report(Usage(meter="calls", values={"calls": 3})))
    blocked: list[bool] = []

    def clear_while_a_report_races() -> None:
        racer.start()
        racer.join(0.2)
        blocked.append(racer.is_alive())
        original()

    setattr(analytics, name, clear_while_a_report_races)
    ctx.finish()
    racer.join(5)
    assert blocked == [True]
    payload = json.loads(state.start()["x-fs-metering"])
    assert kind not in payload
    assert payload["measurements"] == [{"meter": "calls", "values": {"calls": 3}}]
    assert len(caplog.messages) == 1
