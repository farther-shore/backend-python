"""Properties: analytics-only text beside a measurement."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import Clock, Platform
from farthershore_backend import Client, HTTPResponse, StreamMeter, Usage, UsageError
from farthershore_backend._usage import Measurement, Reporter
from test_usage import stamped, verified


class Late:
    """A request whose response has started: usage goes to ``deliver``."""

    def __init__(self) -> None:
        self.sent: list[Measurement] = []
        self.warnings: list[str] = []
        self.reporter = Reporter(
            secret_key="fsrt_test",
            method="POST",
            path="/v1/chat",
            response=None,
            deliver=self._deliver,
            submit=self._submit,
            submit_event=self._submit,
            post_events=lambda _events: None,
            subscriber_id="sub_1",
            on_warn=self.warnings.append,
        )

    def _deliver(self, measurements: list[Measurement], units: dict[str, str] | None) -> None:
        self.sent = measurements

    def _submit(self, run: Callable[[], Any]) -> Future[Any]:
        raise AssertionError("not used")


@pytest.mark.parametrize(
    ("given", "kept", "dropped"),
    [
        ({"region": "eu", "cached": True}, {"region": "eu", "cached": True}, None),
        (
            {"region": "eu", "n": 3, "Bad": "x", "bad_text": "\ud800"},
            {"region": "eu"},
            '"Bad", "bad_text", "n"',
        ),
        ("text", None, '"properties"'),
    ],
)
def test_properties_never_fail_a_report(given: Any, kept: Any, dropped: str | None) -> None:
    late = Late()
    late.reporter.report([Usage(meter="tokens", values={"input": 5}, properties=given)])

    assert late.sent[0].get("properties") == kept
    assert len(late.warnings) == (dropped is not None)
    if dropped is not None:
        assert late.warnings == [
            "a usage report left out what analytics cannot store: properties "
            f"{dropped}. A measurement carries up to 3; a name is lowercase letters, digits "
            'and "_", a value is a boolean or up to 64 bytes of text on one line. '
            "The usage was reported."
        ]


def test_no_property_name_can_break_or_flood_the_line_of_the_warning(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    given = {"line\nbreak": "x", "n" * 5000: "y", "region": "eu"}
    context.report(Usage(meter="calls", values={"calls": 1}, properties=given))
    assert stamped(platform, state)["measurements"][0]["properties"] == {"region": "eu"}
    assert warnings == [
        "a usage report left out what analytics cannot store: properties "
        f'"line\\nbreak", "{"n" * 64}…". A measurement carries up to 3; a name is lowercase '
        'letters, digits and "_", a value is a boolean or up to 64 bytes of text on one '
        "line. The usage was reported."
    ]
    assert len(warnings[0].splitlines()) == 1
    assert len(warnings[0]) < 600


def test_amounts_with_different_properties_stay_apart() -> None:
    late = Late()
    late.reporter.report(
        [
            Usage(meter="tokens", values={"input": 5}, properties={"region": "eu"}),
            Usage(meter="tokens", values={"input": 2}, properties={"region": "us"}),
            Usage(meter="tokens", values={"input": 1}, properties={"region": "eu"}),
        ]
    )

    assert late.sent == [
        {"meter": "tokens", "values": {"input": 6}, "properties": {"region": "eu"}},
        {"meter": "tokens", "values": {"input": 2}, "properties": {"region": "us"}},
    ]


TOO_MANY = (
    "a request's usage left out its properties: with them it needs more than 50 measurements, "
    "one for each meter and set of properties. Give properties fewer different values. The "
    "usage was reported."
)


def split(count: int, start: int = 0) -> list[Usage]:
    """``count`` entries of one meter, each with a property value of its own."""
    return [
        Usage(meter="calls", values={"calls": 1}, properties={"job": f"job_{index}"})
        for index in range(start, start + count)
    ]


def test_properties_that_split_usage_too_far_are_left_out_not_the_usage(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    context.report(*split(50))
    assert warnings == []
    # The next call pushes the request past the limit.
    context.report(*split(1, start=50))
    assert stamped(platform, state)["measurements"] == [{"meter": "calls", "values": {"calls": 51}}]
    assert warnings == [TOO_MANY]


def test_properties_may_split_usage_up_to_the_limit() -> None:
    late = Late()
    late.reporter.report(split(50))
    assert [m["properties"]["job"] for m in late.sent] == [f"job_{n}" for n in range(50)]
    assert late.warnings == []


def test_one_late_report_split_too_far_delivers_all_of_its_usage() -> None:
    late = Late()
    late.reporter.report(split(51))
    assert late.sent == [{"meter": "calls", "values": {"calls": 51}}]
    assert late.warnings == [TOO_MANY]


def test_late_reports_that_join_one_delivery_keep_their_usage() -> None:
    late = Late()
    deliver = late.reporter.prepare(split(50))
    late.reporter.prepare(split(1, start=50))
    assert callable(deliver)
    deliver()
    assert late.sent == [{"meter": "calls", "values": {"calls": 51}}]
    assert late.warnings == [TOO_MANY]


def test_too_many_meters_are_refused_with_or_without_properties() -> None:
    late = Late()
    usage = [
        Usage(meter=f"meter_{index}", values={"n": 1}, properties={"region": "eu"})
        for index in range(51)
    ]
    with pytest.raises(UsageError, match="at most 50 meters"):
        late.reporter.report(usage)
    assert (late.sent, late.warnings) == ([], [])


def test_the_warning_of_a_joined_report_runs_after_the_lock_is_free() -> None:
    late = Late()
    free: list[bool] = []

    def warn(_message: str) -> None:
        taken = late.reporter._lock.acquire(blocking=False)
        free.append(taken)
        if taken:
            late.reporter._lock.release()

    late.reporter._on_warn = warn
    late.reporter.prepare(split(50))
    late.reporter.prepare(split(1, start=50))
    assert free == [True]


def test_stream_properties_describe_the_whole_stream() -> None:
    late = Late()
    meter = StreamMeter(late.reporter, None)
    meter.add(Usage(meter="tokens", values={"input": 5}, properties={"region": "eu"}))
    meter.add(Usage(meter="tokens", values={"input": 2}, properties={"region": "us", "done": True}))
    meter.end()

    assert late.sent == [
        {"meter": "tokens", "values": {"input": 7}, "properties": {"done": True, "region": "us"}}
    ]
    assert late.warnings == []


UNMEASURED = (
    "a usage report left out its properties: they describe a measurement, so they need "
    "a meter and values. The usage was reported."
)
CREDITS = {"credits": "7.5"}


def background(platform: Platform, client: Client, usage: Usage) -> None:
    counted = HTTPResponse(200, body=b'{"accepted":true,"stop":false}')
    platform.fail["/_fs/usage/reports"] = counted
    client.report_background_usage(
        usage,
        source="sandbox",
        subscriber_id="sub_1",
        report_url=platform.report_url,
        event_id="evt_1",
        occurred_at=datetime(2026, 12, 15, tzinfo=UTC),
    )


def test_a_report_of_units_alone_warns_once_that_it_has_nowhere_to_keep_properties(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    context.report(Usage(units_consumed=CREDITS, properties={"region": "eu", "cached": True}))
    assert warnings == [UNMEASURED]
    body = stamped(platform, state)
    assert body["unitsConsumed"] == CREDITS
    assert "measurements" not in body


@pytest.mark.parametrize("given", [None, {}])
def test_units_alone_without_properties_warn_of_nothing(
    platform: Platform, client: Client, clock: Clock, warnings: list[str], given: Any
) -> None:
    context, _ = verified(platform, client, clock)
    context.report(Usage(units_consumed=CREDITS, properties=given))
    background(platform, client, Usage(units_consumed=CREDITS, properties=given))
    meter = context.meter_stream()
    meter.add(Usage(units_consumed=CREDITS, properties=given))
    meter.end()
    assert warnings == []


def test_background_usage_of_units_alone_warns_once_that_it_has_nowhere_to_keep_properties(
    platform: Platform, client: Client, warnings: list[str]
) -> None:
    background(platform, client, Usage(units_consumed=CREDITS, properties={"region": "eu"}))
    assert warnings == [UNMEASURED]
    (body,) = platform.bodies["/_fs/usage/reports"]
    assert body == {
        "source": "sandbox",
        "subscriberId": "sub_1",
        "eventId": "evt_1",
        "occurredAt": "2026-12-15T00:00:00.000Z",
        "unitsConsumed": CREDITS,
    }


def test_a_stream_of_units_alone_warns_once_when_it_ends(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    meter = context.meter_stream()
    meter.add(Usage(units_consumed={"credits": "7"}, properties={"region": "eu"}))
    meter.add(Usage(units_consumed={"credits": "0.5"}, properties={"region": "us"}))
    assert warnings == []
    meter.end()
    assert warnings == [UNMEASURED]
    body = stamped(platform, state)
    assert body["unitsConsumed"] == CREDITS
    assert "measurements" not in body


def test_a_stream_keeps_the_properties_of_units_for_the_measurement_that_follows(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    meter = context.meter_stream()
    meter.add(Usage(units_consumed=CREDITS, properties={"region": "eu"}))
    meter.add(Usage(meter="calls", values={"calls": 1}))
    meter.end()
    body = stamped(platform, state)
    assert body["unitsConsumed"] == CREDITS
    assert body["measurements"] == [
        {"meter": "calls", "values": {"calls": 1}, "properties": {"region": "eu"}}
    ]
    assert warnings == []


class Flag:
    """A boolean that is not a ``bool`` and gives it with ``item()``, like ``np.bool_``."""

    dtype = SimpleNamespace(kind="b")

    def item(self) -> bool:
        return True


def test_a_boolean_numpy_holds_is_stored_as_the_plain_boolean(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    given: Any = {"cached": Flag()}
    context.report(Usage(meter="calls", values={"calls": 1}, properties=given))
    assert stamped(platform, state)["measurements"][0]["properties"] == {"cached": True}
    assert warnings == []
