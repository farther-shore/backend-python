"""Analytics events sent on their own call, held to the cases every backend SDK passes.

``fs.track()`` with no request: the shared cases pin the body, the signature,
what is dropped and how each answer is read.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import pytest

from conftest import load
from farthershore_backend import Client, HTTPRequest, HTTPResponse
from farthershore_backend._events_report import events_report_body
from farthershore_backend._wire import hmac_base64url

CASES = load("events-report.json")
ACCEPTED = [{"status": 202, "body": {"accepted": True}}]
NOT_RECORDED = re.compile(r"track\(.*\) was not recorded: .+")


class Gateway:
    """Answers each call with the next response, and refuses any other call."""

    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self.answers = answers
        self.sent: list[HTTPRequest] = []

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        answer = self.answers[len(self.sent)]
        self.sent.append(request)
        return HTTPResponse(status=answer["status"], body=json.dumps(answer["body"]).encode())


def client(gateway: Any) -> Client:
    return Client._with_clock(
        now=lambda: 1_800_000_000.0,
        sleep=lambda _seconds: None,
        secret_key=CASES["secret"],
        http_client=gateway,
    )


def arguments(change: dict[str, Any]) -> dict[str, Any]:
    """The Python arguments for a case's wire names: the first shared event, changed."""
    fields = {
        "subscriberId": CASES["subscriberId"],
        "reportUrl": CASES["reportUrl"],
        "name": "export.finished",
        "dedupeKey": "job-1",
        **change,
    }
    given = {
        "subscriber_id": fields["subscriberId"],
        "report_url": fields["reportUrl"],
        "name": fields["name"],
    }
    for wire, name in (("properties", "properties"), ("at", "at"), ("dedupeKey", "dedupe_key")):
        if fields.get(wire) is not None:
            given[name] = fields[wire]
    return given


def track(fs: Client, asynchronous: bool, given: dict[str, Any]) -> None:
    """Track through the blocking call or the async one, which must behave alike."""
    if asynchronous:
        assert asyncio.run(fs.track_async(**given)) is None
    else:
        assert fs.track(**given) is None  # type: ignore[func-returns-value]


def names(cases: list[dict[str, Any]]) -> list[str]:
    return [case["name"] for case in cases]


both = pytest.mark.parametrize("asynchronous", [False, True], ids=["track", "track_async"])


@both
@pytest.mark.parametrize("case", CASES["tracked"], ids=names(CASES["tracked"]))
def test_sends_the_shared_bodies(
    case: dict[str, Any], asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway(ACCEPTED)
    track(client(gateway), asynchronous, arguments(case["input"]))

    (request,) = gateway.sent
    assert request.method == "POST"
    assert request.url == CASES["reportUrl"]
    # The exact bytes: compact JSON, keys in the order every SDK writes them.
    assert request.body == json.dumps(case["body"], separators=(",", ":")).encode()
    assert request.headers == {
        "Authorization": f"Bearer {CASES['secret']}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-fs-metering-sig": case["signature"],
    }
    assert case["signature"] == hmac_base64url(request.body, CASES["secret"])
    # One warning names everything that was left out.
    assert len(warnings) == min(len(case["leftOut"]), 1)
    for name in case["leftOut"]:
        assert name in warnings[0]


@both
@pytest.mark.parametrize("case", CASES["dropped"], ids=names(CASES["dropped"]))
def test_drops_what_cannot_be_recorded_and_says_why(
    case: dict[str, Any], asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway([])
    track(client(gateway), asynchronous, arguments(case["change"]))
    assert gateway.sent == []
    assert len(warnings) == 1
    assert NOT_RECORDED.fullmatch(warnings[0])


@both
@pytest.mark.parametrize("case", CASES["answers"], ids=names(CASES["answers"]))
def test_reads_the_shared_answers(
    case: dict[str, Any], asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway(case["responses"])
    track(client(gateway), asynchronous, arguments({}))
    assert len(gateway.sent) == len(case["responses"])
    # Every try sends the same bytes.
    assert len({request.body for request in gateway.sent}) == 1
    assert (warnings == []) is case["recorded"]
    for warning in warnings:
        assert NOT_RECORDED.fullmatch(warning)


@both
def test_no_answer_is_tried_again_and_then_dropped_with_a_warning(
    asynchronous: bool, warnings: list[str]
) -> None:
    tries: list[bytes | None] = []

    def offline(request: HTTPRequest) -> HTTPResponse:
        tries.append(request.body)
        raise OSError("offline")

    track(client(offline), asynchronous, arguments({}))
    assert len(tries) == 4
    assert len(set(tries)) == 1
    assert warnings == ['track("export.finished") was not recorded: offline']


@both
def test_a_platform_that_stays_busy_is_tried_again_with_the_same_ids_and_then_warns(
    asynchronous: bool, warnings: list[str]
) -> None:
    busy = {"status": 503, "body": {"error": {"code": "usage_report_unavailable"}}}
    gateway = Gateway([busy] * 4)
    track(client(gateway), asynchronous, arguments({}))
    assert len(gateway.sent) == 4
    # Every try carries the same event id, so the platform records it once.
    assert len({request.body for request in gateway.sent}) == 1
    assert warnings == [
        'track("export.finished") was not recorded: the platform returned HTTP 503 '
        "usage_report_unavailable"
    ]


@both
def test_no_name_can_break_or_flood_the_line_of_a_warning(
    asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway([])
    given = arguments(
        {
            "name": "export\nfinished" + "x" * 5000,
            "properties": {"line\nbreak": "x", "n" * 5000: "y"},
        }
    )
    track(client(gateway), asynchronous, given)
    assert gateway.sent == []
    call = f'track("export\\nfinished{"x" * 49}…")'
    assert warnings == [
        f'{call} left out what analytics cannot store: properties "line\\nbreak", '
        f'"{"n" * 64}…". An event carries up to 8; a name is lowercase letters, digits and '
        '"_", a value is a number, a boolean or up to 64 bytes of text on one line. '
        "The event keeps the rest.",
        f"{call} was not recorded: Use lowercase dot-separated event names, at most 64 "
        "characters, e.g. report.exported.",
    ]
    for warning in warnings:
        assert len(warning.splitlines()) == 1
        assert len(warning) < 600


def test_a_refusal_names_what_the_platform_answered(warnings: list[str]) -> None:
    refused = next(case for case in CASES["answers"] if case["name"] == "refused")
    client(Gateway(refused["responses"])).track(**arguments({}))
    assert warnings == [f'track("export.finished") was not recorded: {refused["reason"]}']


def test_takes_a_datetime_for_the_time() -> None:
    gateway = Gateway(ACCEPTED)
    client(gateway).track(**arguments({"at": datetime(2026, 1, 1, tzinfo=UTC)}))
    assert gateway.sent[0].body is not None
    assert json.loads(gateway.sent[0].body)["events"][0]["at"] == 1767225600000


def sent_ids(gateway: Gateway) -> list[str]:
    return [json.loads(request.body or b"")["events"][0]["id"] for request in gateway.sent]


def test_each_event_without_a_dedupe_key_gets_a_new_id() -> None:
    gateway = Gateway([*ACCEPTED, *ACCEPTED])
    fs = client(gateway)
    given = arguments({"dedupeKey": None})
    fs.track(**given)
    fs.track(**given)
    assert len(set(sent_ids(gateway))) == 2


DEDUPE = CASES["dedupe"]


@both
@pytest.mark.parametrize(
    "case",
    # With no request, an event of no customer is dropped: `dropped` covers it.
    [case for case in DEDUPE["derived"] if case["subscriberId"]],
    ids=lambda case: f"{case['subscriberId']}/{case['name']}/{case['dedupeKey']}",
)
def test_a_dedupe_key_is_the_customers_own(
    case: dict[str, Any], asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway([*ACCEPTED, *ACCEPTED])
    fs = client(gateway)
    for _ in range(2):
        track(fs, asynchronous, arguments(case))
    # Byte for byte the id every SDK derives, the same on a retry.
    assert sent_ids(gateway) == [case["id"], case["id"]]
    assert warnings == []


def test_the_shared_cases_give_two_customers_two_ids_for_one_key() -> None:
    ids = {
        (case["subscriberId"], case["name"], case["dedupeKey"]): case["id"]
        for case in DEDUPE["derived"]
    }
    first = ids[("sub_customer_1", "sync.finished", "2026-12-26")]
    other = ids[("sub_customer_2", "sync.finished", "2026-12-26")]
    assert first != other
    assert len(set(ids.values())) == len(ids)


@both
@pytest.mark.parametrize("case", DEDUPE["fresh"], ids=lambda case: case["case"])
def test_an_empty_dedupe_key_is_no_key(
    case: dict[str, Any], asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway([*ACCEPTED, *ACCEPTED])
    fs = client(gateway)
    given = {**arguments({"name": "sync.finished"}), "dedupe_key": case["dedupeKey"]}
    for _ in range(2):
        track(fs, asynchronous, given)
    first, second = sent_ids(gateway)
    assert first != second
    assert warnings == []


def test_text_outside_ascii_is_sent_as_utf8_like_every_other_sdk() -> None:
    gateway = Gateway(ACCEPTED)
    client(gateway).track(**arguments({"properties": {"city": "東京 😀"}}))
    body = gateway.sent[0].body
    assert body is not None
    assert '"city":"東京 😀"'.encode() in body
    assert gateway.sent[0].headers["x-fs-metering-sig"] == hmac_base64url(body, CASES["secret"])


@both
@pytest.mark.parametrize(
    "given",
    [
        {"subscriber_id": None, "report_url": None, "name": None},
        {"subscriber_id": 7, "report_url": 7, "name": 7, "properties": 7, "at": "x"},
        {"subscriber_id": "sub", "report_url": "https://x.example", "name": object()},
        {"subscriber_id": "sub", "report_url": "https://x.example", "name": "a", "dedupe_key": 7},
    ],
)
def test_never_raises_whatever_it_is_given(
    given: dict[str, Any], asynchronous: bool, warnings: list[str]
) -> None:
    gateway = Gateway([])
    track(client(gateway), asynchronous, given)
    assert gateway.sent == []
    assert warnings
    assert NOT_RECORDED.fullmatch(warnings[-1])


@both
def test_a_failing_logger_cannot_break_the_job(asynchronous: bool) -> None:
    import logging

    class Broken(logging.Logger):
        def warning(self, *_args: Any, **_options: Any) -> None:
            raise RuntimeError("logger failed")

    def offline(_request: HTTPRequest) -> HTTPResponse:
        raise OSError("offline")

    fs = Client._with_clock(
        now=lambda: 1_800_000_000.0,
        sleep=lambda _seconds: None,
        secret_key=CASES["secret"],
        http_client=offline,
        logger=Broken("broken"),
    )
    track(fs, asynchronous, arguments({"properties": {"Bad": 1}}))


def test_needs_no_startup_call() -> None:
    gateway = Gateway(ACCEPTED)
    fs = client(gateway)
    fs.track(**arguments({}))
    assert fs.is_ready is False
    assert [request.url for request in gateway.sent] == [CASES["reportUrl"]]


class Slow:
    """A gateway that answers only once it is told to."""

    def __init__(self) -> None:
        self.sending, self.answer = threading.Event(), threading.Event()

    def __call__(self, _request: HTTPRequest) -> HTTPResponse:
        self.sending.set()
        assert self.answer.wait(5)
        return HTTPResponse(status=202, body=b'{"accepted":true}')


def test_flush_and_close_wait_for_an_event_being_sent() -> None:
    gateway = Slow()
    fs = Client(secret_key=CASES["secret"], http_client=gateway)
    with ThreadPoolExecutor() as worker:
        tracking = worker.submit(lambda: fs.track(**arguments({})))
        assert gateway.sending.wait(5)
        assert fs.flush(timeout=0) is False
        assert fs.close(timeout=0) is False
        gateway.answer.set()
        assert tracking.result(timeout=5) is None
    assert fs.close(timeout=0) is True


def test_flush_waits_for_an_event_tracked_from_async_code() -> None:
    gateway = Slow()
    fs = Client(secret_key=CASES["secret"], http_client=gateway)

    async def job() -> None:
        tracking = asyncio.ensure_future(fs.track_async(**arguments({})))
        assert await asyncio.to_thread(gateway.sending.wait, 5)
        assert await fs.flush_async(timeout=0) is False
        gateway.answer.set()
        assert await tracking is None
        assert await fs.flush_async(timeout=5) is True

    asyncio.run(job())
    assert fs.close(timeout=5) is True


def test_an_async_send_runs_to_its_end_when_the_task_is_cancelled() -> None:
    gateway = Slow()
    fs = Client(secret_key=CASES["secret"], http_client=gateway)

    async def job() -> None:
        tracking = asyncio.ensure_future(fs.track_async(**arguments({})))
        assert await asyncio.to_thread(gateway.sending.wait, 5)
        tracking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tracking
        gateway.answer.set()
        assert await fs.flush_async(timeout=5) is True

    asyncio.run(job())
    assert fs.close(timeout=5) is True


def test_events_of_a_request_name_the_request_and_no_route() -> None:
    shared = CASES["fromRequest"]
    body = events_report_body(
        CASES["subscriberId"], shared["body"]["events"], request_id=shared["requestId"]
    )
    assert body == json.dumps(shared["body"], separators=(",", ":")).encode()
    assert list(json.loads(body)) == ["eventsVersion", "subscriberId", "requestId", "events"]
