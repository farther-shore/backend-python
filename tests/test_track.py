"""ctx.track(): analytics never breaks or slows a request.

It never raises. What cannot be recorded is left out and named in one warning.
Each event goes to the platform on a call of its own, in the background,
whatever becomes of the response.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from concurrent import futures
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import Clock, Platform, load
from farthershore_backend import (
    Client,
    Context,
    HTTPRequest,
    HTTPResponse,
    IncomingRequest,
    Usage,
    _client,
    _wire,
)
from farthershore_backend import _product_events as pe
from farthershore_backend._product_events import ProductEventError
from farthershore_backend._track import record_event, storable_event_properties
from farthershore_backend._vocabulary import MAX_EVENT_PROPERTIES
from farthershore_backend._warnings import quoted
from farthershore_backend.adapter import ResponseState
from farthershore_backend.testing import TrackedEvent, member
from test_reporter_phases import Harness
from test_usage import verified

PROPERTIES = load("event-properties.json")
REPORT = load("events-report.json")
CALL = Usage(meter="calls", values={"calls": 1})
REPORTS_PATH = "/_fs/usage/reports"
LEFT_OUT = (
    'An event carries up to 8; a name is lowercase letters, digits and "_", a value is a '
    "number, a boolean or up to 64 bytes of text on one line. The event keeps the rest."
)


def sent(platform: Platform, client: Client) -> list[TrackedEvent]:
    """Wait for the sends in flight and return the events the platform took."""
    assert client.flush(5)
    return platform.tracked


# ---- the properties an event keeps --------------------------------------


@pytest.mark.parametrize("case", PROPERTIES["cases"], ids=lambda case: case["name"])
def test_the_properties_an_event_keeps(case: dict[str, Any]) -> None:
    stored, dropped = storable_event_properties(case.get("properties"))
    assert stored == case["stored"]
    # Name order is part of the contract: it decides which eight are kept.
    if case["stored"] is not None:
        assert stored is not None
        assert list(stored) == list(case["stored"])
    assert dropped == case["dropped"]


def test_numbers_that_are_not_finite_are_left_out() -> None:
    given = {
        "nan": float("nan"),
        "up": float("inf"),
        "down": float("-inf"),
        "huge": 10**400,
        "zero": 0,
        "big": 2**60,
    }
    assert storable_event_properties(given) == (
        {"big": 2**60, "zero": 0},
        ["down", "huge", "nan", "up"],
    )


def test_names_are_ordered_by_utf16_code_unit_and_need_not_be_text() -> None:
    # U+FF5E sorts after U+1F600 by UTF-16 code unit, before it by code point.
    stored, dropped = storable_event_properties({"\uff5e": 1, "\U0001f600": 1, 7: 1, "a": 1})
    assert stored == {"a": 1}
    assert dropped == ["7", "\U0001f600", "\uff5e"]


def test_an_event_stores_what_the_platform_holds() -> None:
    assert MAX_EVENT_PROPERTIES == 8


# ---- tracking in a request ------------------------------------------------


def test_track_sends_the_event_on_a_call_of_its_own(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    assert context.track("report.exported", {"pages": 12, "format": "pdf"}) is None
    (event,) = sent(platform, client)
    assert event.name == "report.exported"
    assert list(event.properties.items()) == [("format", "pdf"), ("pages", 12)]
    signed = context.signed_context
    assert signed is not None
    assert (event.subscriber_id, event.request_id) == (signed.subscriber_id, context.request_id)
    assert platform.count(REPORTS_PATH) == 1
    # The response has nothing to do with it.
    assert state.start() == {}
    assert warnings == []


def test_one_track_is_one_call_however_many_a_request_makes(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock)
    for index in range(25):
        context.track("report.exported", {"index": index})
    assert sorted(event.properties["index"] for event in sent(platform, client)) == list(range(25))
    assert platform.count(REPORTS_PATH) == 25
    assert all(len(body["events"]) == 1 for body in platform.bodies[REPORTS_PATH])
    assert warnings == []


def test_track_keeps_the_event_and_warns_of_the_properties_it_leaves_out(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("report.exported", {"format": "pdf", "Title": "Q3", "note": "x" * 65})
    (event,) = sent(platform, client)
    assert event.properties == {"format": "pdf"}
    assert warnings == [
        'track("report.exported") left out what analytics cannot store: '
        f'properties "Title", "note". {LEFT_OUT}'
    ]


def test_track_keeps_the_event_when_no_property_can_be_stored(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("report.exported", ["pdf"])  # type: ignore[arg-type]
    assert client.flush(5)
    (body,) = platform.bodies[REPORTS_PATH]
    assert [sorted(event) for event in body["events"]] == [["id", "name"]]
    assert len(warnings) == 1
    assert 'properties "properties".' in warnings[0]


class Unprintable:
    """A name that cannot even be printed."""

    def __str__(self) -> str:
        raise ValueError("no text")


@pytest.mark.parametrize(
    ("name", "call"),
    [
        ("Report Exported", 'track("Report Exported")'),
        ("", 'track("")'),
        (42, 'track("42")'),
        (None, 'track("None")'),
        (Unprintable(), "track(Unprintable)"),
    ],
)
def test_track_warns_and_drops_an_event_with_a_name_that_is_not_one(
    platform: Platform, client: Client, clock: Clock, warnings: list[str], name: Any, call: str
) -> None:
    context, _ = verified(platform, client, clock)
    assert context.track(name) is None
    assert sent(platform, client) == []
    assert platform.count(REPORTS_PATH) == 0
    assert warnings == [
        f"{call} was not recorded: Use lowercase dot-separated event names, at most 64 "
        "characters, e.g. report.exported."
    ]


@pytest.mark.parametrize(
    ("name", "printed"),
    [
        ("report.exported", '"report.exported"'),
        ("exporté.日本", '"exporté.日本"'),
        ('say "hi"\\', '"say \\"hi\\"\\\\"'),
        (
            "a\nb\r\tc\x00\x7f\x85\u2028\u2029\ud800",
            '"a\\nb\\r\\tc\\u0000\\u007f\\u0085\\u2028\\u2029\\ud800"',
        ),
        ("x" * 64, f'"{"x" * 64}"'),
        ("x" * 65, f'"{"x" * 64}…"'),
        (7, '"7"'),
    ],
)
def test_a_name_in_a_warning_is_quoted_on_one_line_and_cut(name: object, printed: str) -> None:
    assert quoted(name) == printed


def test_no_name_can_break_or_flood_the_line_of_a_warning(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("report.exported", {"line\nbreak": "x", "n" * 5000: "y", "format": "pdf"})
    context.track("report\nexported" + "x" * 5000)
    (event,) = sent(platform, client)
    assert event.properties == {"format": "pdf"}
    assert warnings == [
        'track("report.exported") left out what analytics cannot store: properties '
        f'"line\\nbreak", "{"n" * 64}…". {LEFT_OUT}',
        f'track("report\\nexported{"x" * 49}…") was not recorded: Use lowercase '
        "dot-separated event names, at most 64 characters, e.g. report.exported.",
    ]
    for warning in warnings:
        assert len(warning.splitlines()) == 1
        assert len(warning) < 600


@pytest.mark.parametrize(
    ("at", "why"),
    [
        (-1, "Use nonnegative safe epoch milliseconds."),
        (True, "Use nonnegative safe epoch milliseconds."),
        ("2026-01-01", "Use nonnegative safe epoch milliseconds."),
        (datetime(1969, 12, 31, tzinfo=UTC), "Use nonnegative safe epoch milliseconds."),
        (
            datetime(2026, 1, 1),
            "at must be a datetime with a time zone, such as datetime.now(timezone.utc), "
            "or milliseconds since 1970",
        ),
    ],
)
def test_track_warns_and_drops_an_event_with_a_time_that_is_not_one(
    platform: Platform, client: Client, clock: Clock, warnings: list[str], at: Any, why: str
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("report.exported", at=at)
    assert sent(platform, client) == []
    assert platform.count(REPORTS_PATH) == 0
    assert warnings == [f'track("report.exported") was not recorded: {why}']


def test_track_warns_and_drops_an_event_with_a_dedupe_key_that_is_not_text(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("report.exported", dedupe_key=7)  # type: ignore[arg-type]
    assert sent(platform, client) == []
    assert warnings == [
        'track("report.exported") was not recorded: Reuse a string dedupe_key for retries.'
    ]


@pytest.mark.parametrize(
    "at",
    [
        1767225600000,
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 3, tzinfo=timezone(timedelta(hours=3))),
        datetime(2026, 1, 1, 0, 0, 0, 999, tzinfo=UTC),
    ],
)
def test_track_takes_a_datetime_or_milliseconds_for_the_time(
    platform: Platform, client: Client, clock: Clock, at: Any
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("sandbox.started", at=at)
    assert [event.at for event in sent(platform, client)] == [1767225600000]


def for_customer(
    platform: Platform, client: Client, clock: Clock, subscriber_id: str, **sign: Any
) -> tuple[Context, ResponseState]:
    """Verify a request of one customer."""
    state = ResponseState()
    request = platform.request(caller=member(subscriber_id, "user-1"), clock=clock, **sign)
    context = client.verify_request(
        IncomingRequest(
            method=request.method, path=request.path, headers=request.headers, response=state
        )
    )
    return context, state


@pytest.mark.parametrize(
    "case",
    REPORT["dedupe"]["derived"],
    ids=lambda case: f"{case['subscriberId']}/{case['name']}/{case['dedupeKey']}",
)
def test_a_dedupe_key_is_the_customers_own(
    platform: Platform, client: Client, clock: Clock, case: dict[str, Any]
) -> None:
    # The id every SDK derives from the request's customer, the name and the key.
    context, _ = for_customer(platform, client, clock, case["subscriberId"])
    context.track(case["name"], dedupe_key=case["dedupeKey"])
    context.track(case["name"], dedupe_key=case["dedupeKey"])
    context.track(case["name"])
    assert client.flush(5)
    ids = [body["events"][0]["id"] for body in platform.bodies[REPORTS_PATH]]
    assert sorted(ids).count(case["id"]) == 2
    assert len(set(ids)) == 2
    # The platform counts the keyed event once.
    assert len(platform.tracked) == 2


def test_the_same_dedupe_key_for_two_customers_is_two_events(
    platform: Platform, client: Client, clock: Clock
) -> None:
    for subscriber_id in ("sub_customer_1", "sub_customer_2", "sub_customer_1"):
        context, _ = for_customer(platform, client, clock, subscriber_id)
        context.track("sync.finished", dedupe_key="2026-12-26")
        assert client.flush(5)
    first, second = platform.tracked
    assert (first.subscriber_id, second.subscriber_id) == ("sub_customer_1", "sub_customer_2")
    assert first.id != second.id
    assert platform.count(REPORTS_PATH) == 3


@pytest.mark.parametrize("case", REPORT["dedupe"]["fresh"], ids=lambda case: case["case"])
def test_an_empty_dedupe_key_is_no_key(
    platform: Platform, client: Client, clock: Clock, warnings: list[str], case: dict[str, Any]
) -> None:
    context, _ = verified(platform, client, clock)
    context.track("sync.finished", dedupe_key=case["dedupeKey"])
    context.track("sync.finished", dedupe_key=case["dedupeKey"])
    first, second = sent(platform, client)
    assert first.id != second.id
    assert warnings == []


def test_track_async_is_track_for_code_that_awaits(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock)

    async def handler() -> None:
        assert await context.track_async("report.exported", {"format": "pdf"}, at=7) is None
        assert await context.track_async("Report Exported") is None

    asyncio.run(handler())
    (event,) = sent(platform, client)
    assert (event.name, event.properties, event.at) == ("report.exported", {"format": "pdf"}, 7)
    assert len(warnings) == 1
    assert warnings[0].startswith('track("Report Exported") was not recorded: ')


# ---- a number is sent as the number it is --------------------------------


class Scalar(float):
    """A float that prints as NumPy's do: ``np.float64(1.5)``."""

    def __repr__(self) -> str:
        return f"np.float64({float(self)})"

    __str__ = __repr__


class Count(int):
    """An int that prints with its type's name around it."""

    def __repr__(self) -> str:
        return f"Count({int(self)})"

    __str__ = __repr__


NUMBERS = {"score": Scalar(1.5), "tiny": Scalar(2.5e-9), "rows": Count(12), "cached": True}
AS_SENT = b'"properties":{"cached":true,"rows":12,"score":1.5,"tiny":2.5e-9}'


def test_track_sends_a_number_of_a_subclass_as_the_plain_number(
    platform: Platform, clock: Clock, warnings: list[str]
) -> None:
    recorder = Recorder(platform)
    client = platform.client(http_client=recorder, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock)
    context.track("report.scored", NUMBERS)
    client.track(
        subscriber_id="sub_1",
        report_url=platform.report_url,
        name="report.scored",
        properties=NUMBERS,
    )
    assert client.flush(5)
    assert len(recorder.sent) == 2
    assert all(AS_SENT in (request.body or b"") for request in recorder.sent)
    assert [event.properties for event in platform.tracked] == [
        {"cached": True, "rows": 12, "score": 1.5, "tiny": 2.5e-9}
    ] * 2
    assert warnings == []


class Scalar:
    """What ``np.int64``, ``np.bool_`` and other NumPy values offer: a kind and ``item()``."""

    def __init__(self, kind: str, value: Any) -> None:
        self.dtype = SimpleNamespace(kind=kind)
        self._value = value

    def item(self) -> Any:
        if isinstance(self._value, Exception):
            raise self._value
        return self._value


HELD: Any = {"cached": Scalar("b", True), "rows": Scalar("i", 1200), "score": Scalar("f", 1.5)}
NOT_HELD: Any = {
    "broken": Scalar("i", ValueError("no item")),
    "many": Scalar("i", [1, 2]),
    "rows": 3,
    # A duration and a date in nanoseconds: ``item()`` gives a bare integer.
    "took": Scalar("m", 5_000_000_000),
    "at": Scalar("M", 1_767_225_600_000_000_000),
}


@pytest.mark.parametrize(
    ("given", "properties", "left_out"),
    [
        (HELD, b'"properties":{"cached":true,"rows":1200,"score":1.5}}', None),
        (NOT_HELD, b'"properties":{"rows":3}}', 'properties "at", "broken", "many", "took".'),
    ],
    ids=["plain values", "neither a number nor a boolean"],
)
def test_track_sends_the_plain_value_that_a_numpy_scalar_holds(
    platform: Platform,
    clock: Clock,
    warnings: list[str],
    given: Any,
    properties: bytes,
    left_out: str | None,
) -> None:
    recorder = Recorder(platform)
    client = platform.client(http_client=recorder, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock)
    context.track("report.scored", given)
    client.track(
        subscriber_id="sub_1",
        report_url=platform.report_url,
        name="report.scored",
        properties=given,
    )
    assert client.flush(5)
    assert len(recorder.sent) == 2
    assert all(properties in (request.body or b"") for request in recorder.sent)
    expected = []
    if left_out is not None:
        what = 'track("report.scored") left out what analytics cannot store'
        expected = [f"{what}: {left_out} {LEFT_OUT}"] * 2
    assert warnings == expected


# ---- the call an event goes on -------------------------------------------


class Recorder:
    """A platform transport that keeps the requests sent to the report address."""

    def __init__(self, platform: Platform) -> None:
        self._platform = platform
        self.sent: list[HTTPRequest] = []

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        if request.url == self._platform.report_url:
            self.sent.append(request)
        return self._platform.transport(request)


@pytest.mark.parametrize("started", [False, True], ids=["before the response", "after it started"])
def test_the_call_names_the_customer_and_the_request_and_no_route(
    platform: Platform, clock: Clock, warnings: list[str], started: bool
) -> None:
    recorder = Recorder(platform)
    client = platform.client(http_client=recorder, _now=clock, _sleep=lambda _seconds: None)
    shared = REPORT["fromRequest"]
    context, state = for_customer(
        platform, client, clock, REPORT["subscriberId"], request_id=shared["requestId"]
    )
    if started:
        state.start()
    context.track("export.finished", dedupe_key="job-1")
    assert client.flush(5)

    (request,) = recorder.sent
    # The shared body, byte for byte: the request's own id beside the customer.
    assert request.body == json.dumps(shared["body"], separators=(",", ":")).encode()
    assert request.method == "POST"
    assert request.headers == {
        "Authorization": f"Bearer {platform.secret_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-fs-metering-sig": _wire.hmac_base64url(request.body, platform.secret_key),
    }
    (event,) = platform.tracked
    assert (event.name, event.id) == ("export.finished", shared["body"]["events"][0]["id"])
    assert (event.subscriber_id, event.request_id) == (REPORT["subscriberId"], context.request_id)
    assert platform.reports == []
    assert warnings == []


def test_an_event_tracked_with_no_response_goes_on_its_own_call(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    context, _ = verified(platform, client, clock, response=None)
    context.track("report.exported")
    assert [event.name for event in sent(platform, client)] == ["report.exported"]
    assert warnings == []


def test_track_returns_before_the_platform_answers_and_flush_and_close_wait(
    platform: Platform, clock: Clock, warnings: list[str]
) -> None:
    sending, answer = threading.Event(), threading.Event()

    def slow(request: HTTPRequest) -> HTTPResponse:
        if request.url == platform.report_url:
            sending.set()
            assert answer.wait(5)
        return platform.transport(request)

    client = platform.client(http_client=slow, _now=clock, _sleep=lambda _seconds: None)
    context, state = verified(platform, client, clock)
    assert state is not None
    # The send starts at once, and neither the handler nor the response waits for it.
    context.track("report.exported")
    assert sending.wait(5)
    state.start()
    context.finish()
    assert platform.tracked == []
    assert client.flush(timeout=0) is False
    answer.set()
    assert client.flush(5) is True
    assert [event.name for event in platform.tracked] == ["report.exported"]
    context.track("report.closed")
    assert client.close(5) is True
    assert len(platform.tracked) == 2
    assert platform.count(REPORTS_PATH) == 2
    assert warnings == []


OPENED, CLOSED = "report.opened", "report.closed"


class Held:
    """A platform that takes each of two events only once that event is released."""

    def __init__(self, platform: Platform) -> None:
        self._platform = platform
        self.sending = {OPENED: threading.Event(), CLOSED: threading.Event()}
        self.release = {OPENED: threading.Event(), CLOSED: threading.Event()}
        self.taken = {OPENED: threading.Event(), CLOSED: threading.Event()}

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        if request.url != self._platform.report_url:
            return self._platform.transport(request)
        assert request.body is not None
        (event,) = json.loads(request.body)["events"]
        self.sending[event["name"]].set()
        assert self.release[event["name"]].wait(5)
        try:
            return self._platform.transport(request)
        finally:
            self.taken[event["name"]].set()


def once_waiting(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Return what is set once the client has started to wait for its sends."""
    waiting = threading.Event()

    def wait(*given: Any, **options: Any) -> Any:
        waiting.set()
        return futures.wait(*given, **options)

    monkeypatch.setattr(_client, "wait", wait)
    return waiting


@pytest.mark.parametrize("asynchronous", [False, True], ids=["flush", "flush_async"])
def test_flush_waits_for_the_sends_in_flight_when_it_is_called_and_none_started_later(
    platform: Platform,
    clock: Clock,
    warnings: list[str],
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
) -> None:
    held = Held(platform)
    client = platform.client(http_client=held, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock)
    waiting = once_waiting(monkeypatch)

    def flush() -> bool:
        if asynchronous:
            return asyncio.run(client.flush_async(5))
        return client.flush(5)

    context.track(OPENED)
    assert held.sending[OPENED].wait(5)
    with futures.ThreadPoolExecutor() as worker:
        flushing = worker.submit(flush)
        assert waiting.wait(5)
        # Another event starts while flush waits, and its send stays stuck.
        context.track(CLOSED)
        assert held.sending[CLOSED].wait(5)
        held.release[OPENED].set()
        assert flushing.result(timeout=10) is True
        assert [event.name for event in platform.tracked] == [OPENED]
        assert client.flush(timeout=0) is False
        held.release[CLOSED].set()
    assert client.close(5) is True
    assert sorted(event.name for event in platform.tracked) == [CLOSED, OPENED]
    assert warnings == []


def test_close_waits_for_every_send_in_flight(
    platform: Platform, clock: Clock, warnings: list[str]
) -> None:
    held = Held(platform)
    client = platform.client(http_client=held, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock)
    context.track(OPENED)
    context.track(CLOSED)
    assert held.sending[OPENED].wait(5)
    assert held.sending[CLOSED].wait(5)
    with futures.ThreadPoolExecutor() as worker:
        closing = worker.submit(client.close, 10)
        held.release[OPENED].set()
        assert held.taken[OPENED].wait(5)
        # One send finishing is not enough: the other is still in flight.
        with pytest.raises(TimeoutError):
            closing.result(timeout=0.3)
        held.release[CLOSED].set()
        assert closing.result(timeout=10) is True
    assert sorted(event.name for event in platform.tracked) == [CLOSED, OPENED]
    assert warnings == []


@pytest.mark.parametrize("asynchronous", [False, True], ids=["close", "close_async"])
def test_close_waits_for_a_send_that_starts_while_it_waits(
    platform: Platform,
    clock: Clock,
    warnings: list[str],
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
) -> None:
    held = Held(platform)
    client = platform.client(http_client=held, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock)
    waiting = once_waiting(monkeypatch)

    def close() -> bool:
        if asynchronous:
            return asyncio.run(client.close_async(10))
        return client.close(10)

    context.track(OPENED)
    assert held.sending[OPENED].wait(5)
    with futures.ThreadPoolExecutor() as worker:
        closing = worker.submit(close)
        assert waiting.wait(5)
        # Unlike flush, close waits until nothing at all is in flight.
        context.track(CLOSED)
        assert held.sending[CLOSED].wait(5)
        held.release[OPENED].set()
        assert held.taken[OPENED].wait(5)
        with pytest.raises(TimeoutError):
            closing.result(timeout=0.3)
        held.release[CLOSED].set()
        assert closing.result(timeout=10) is True
    assert sorted(event.name for event in platform.tracked) == [CLOSED, OPENED]
    assert warnings == []


def test_close_gives_up_at_its_timeout_and_a_later_close_waits_for_what_is_left(
    platform: Platform, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = Held(platform)
    client = platform.client(http_client=held, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock)
    waiting = once_waiting(monkeypatch)
    context.track(OPENED)
    assert held.sending[OPENED].wait(5)
    with futures.ThreadPoolExecutor() as worker:
        closing = worker.submit(client.close, 0.2)
        assert waiting.wait(5)
        context.track(CLOSED)
        assert held.sending[CLOSED].wait(5)
        assert closing.result(timeout=5) is False
        held.release[OPENED].set()
        held.release[CLOSED].set()
    assert client.close(5) is True
    assert sorted(event.name for event in platform.tracked) == [CLOSED, OPENED]


def test_an_event_is_sent_again_with_the_same_bytes_while_the_platform_is_busy(
    platform: Platform, clock: Clock, warnings: list[str]
) -> None:
    recorder = Recorder(platform)
    client = platform.client(http_client=recorder, _now=clock, _sleep=lambda _seconds: None)
    context, _ = verified(platform, client, clock, response=None)
    platform.fail_next_reports(2)
    context.track("report.exported")
    assert client.flush(5)
    assert len(recorder.sent) == 3
    assert len({request.body for request in recorder.sent}) == 1
    assert [event.name for event in platform.tracked] == ["report.exported"]
    assert warnings == []


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            HTTPResponse(status=422, body=b'{"error":{"code":"report_invalid"}}'),
            "the platform returned HTTP 422 report_invalid",
        ),
        (HTTPResponse(status=503, body=b"{}"), "the platform returned HTTP 503"),
        (OSError("offline"), "offline"),
    ],
)
def test_a_failed_send_is_one_warning(
    platform: Platform,
    client: Client,
    clock: Clock,
    warnings: list[str],
    failure: HTTPResponse | Exception,
    reason: str,
) -> None:
    platform.fail[REPORTS_PATH] = failure
    context, _ = verified(platform, client, clock)
    context.track("report.exported")
    assert sent(platform, client) == []
    assert warnings == [f'track("report.exported") was not recorded: {reason}']


def test_a_request_with_no_customer_warns_and_drops(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    request = platform.request(clock=clock)
    context = client.verify_request(request)
    assert context.signed_context is None
    context.track("report.exported")
    assert client.flush(5)
    assert platform.count(REPORTS_PATH) == 0
    assert warnings == [
        'track("report.exported") was not recorded: this request names no customer to record '
        "the event for"
    ]


def test_an_event_is_posted_whatever_the_backend_was_told_about_metering(
    platform: Platform, client: Client, clock: Clock, warnings: list[str]
) -> None:
    # Events are not metering: the platform decides, not what the SDK loaded at startup.
    platform.overrides = {"metering": {"enabled": False}}
    context, _ = verified(platform, client, clock, response=None)
    context.track("report.exported")
    assert [event.name for event in sent(platform, client)] == ["report.exported"]
    assert platform.count(REPORTS_PATH) == 1
    assert warnings == []
    # A key the platform does not let report is refused there, and that is the one warning.
    platform.fail[REPORTS_PATH] = HTTPResponse(
        status=403, body=b'{"error":{"code":"secret_key_out_of_scope"}}'
    )
    context.track("report.viewed")
    assert len(sent(platform, client)) == 1
    assert platform.count(REPORTS_PATH) == 2
    assert warnings == [
        'track("report.viewed") was not recorded: the platform returned HTTP 403 '
        "secret_key_out_of_scope"
    ]


def test_a_failing_logger_cannot_break_the_request(
    platform: Platform, client: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_message: str) -> None:
        raise RuntimeError("logger down")

    monkeypatch.setattr(client._logger, "warning", fail)
    platform.fail[REPORTS_PATH] = OSError("offline")
    context, state = verified(platform, client, clock)
    assert state is not None
    assert context.track("BAD", {"Bad": "x"}) is None
    assert context.track("report.exported", {"Bad": "x"}) is None
    state.start()
    assert context.track("report.viewed") is None
    context.finish()
    assert client.flush(5)


# ---- the reporter ---------------------------------------------------------


def test_the_reporter_refuses_a_malformed_event_and_sends_nothing() -> None:
    harness = Harness()
    with pytest.raises(ProductEventError) as error:
        harness.reporter.track("Report Exported")
    assert error.value.code == "invalid_event_name"
    assert harness.posted == []


@pytest.mark.parametrize(
    "failure",
    [
        OSError("not taken"),
        ProductEventError(pe.v.ProductEventErrorCode.INVALID_BATCH, "not taken"),
    ],
)
def test_the_reporter_warns_once_when_the_event_is_not_taken(failure: Exception) -> None:
    def refuse(_events: list[dict[str, Any]]) -> None:
        raise failure

    harness = Harness()
    warned: list[str] = []
    harness.reporter._on_warn = harness.reporter._analytics._on_warn = warned.append
    harness.reporter._analytics._post_events = refuse
    harness.reporter.record("report.exported")
    assert warned == ['track("report.exported") was not recorded: not taken']


def test_the_reporter_warns_when_the_send_cannot_even_start() -> None:
    def closed(_run: Callable[[], Any]) -> Any:
        raise RuntimeError("cannot schedule new futures after interpreter shutdown")

    harness = Harness()
    warned: list[str] = []
    harness.reporter._on_warn = harness.reporter._analytics._on_warn = warned.append
    harness.reporter._analytics._submit = closed
    harness.reporter.record("report.exported")
    assert harness.posted == []
    assert warned == [
        'track("report.exported") was not recorded: cannot schedule new futures after '
        "interpreter shutdown"
    ]


def test_record_event_warns_of_whatever_the_reporter_raises_and_never_raises() -> None:
    warned: list[str] = []

    def failing(*_args: Any, **_options: Any) -> None:
        raise TypeError("boom")

    assert record_event(failing, warned.append, "report.exported") is None
    assert warned == ['track("report.exported") was not recorded: boom']
    # No sink at all, and a sink that fails, are both silent.
    record_event(failing, None, "report.exported")
    record_event(failing, failing, "report.exported", {"Bad": 1})


def test_record_event_gives_the_reporter_what_can_be_stored() -> None:
    seen: list[Any] = []

    def track(name: str, properties: Any, *, dedupe_key: Any, at: Any) -> None:
        seen.append((name, properties, dedupe_key, at))

    record_event(track, None, "a", {"b": 1, "Bad": 2}, at=datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC))
    record_event(track, None, "a", {}, dedupe_key="k")
    assert seen == [("a", {"b": 1}, None, 1000), ("a", None, "k", None)]


def test_usage_is_untouched_by_the_events_of_its_request(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    assert state is not None
    context.track("report.exported")
    context.report(Usage(meter="calls", values={"calls": 2}))
    headers = state.start()
    assert platform.header_usage(headers) == {"calls": {"calls": 2}}
    assert "events" not in json.loads(headers["x-fs-metering"])
    context.track("report.viewed")
    context.finish()
    assert sorted(event.name for event in sent(platform, client)) == [
        "report.exported",
        "report.viewed",
    ]
    assert platform.reports == []
