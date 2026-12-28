"""What becomes of a tracked event, through the middleware a builder mounts.

An event goes to the platform on a call of its own, started when it is
tracked. Nothing about the response changes that: not the usage it carries, a
handler that fails, a response already started, or a caller that has gone.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from conftest import CALLER, Platform
from farthershore_backend import Client, HTTPRequest, HTTPResponse, Usage
from farthershore_backend import asgi as fs_asgi
from farthershore_backend import wsgi as fs_wsgi
from farthershore_backend.testing import TrackedEvent
from test_asgi import Exchange, scope
from test_wsgi import Exchange as WSGIExchange
from test_wsgi import environ

CALL = Usage(meter="calls", values={"calls": 1})
REPORTS_PATH = "/_fs/usage/reports"
NAME, PROPERTIES = "import.failed", {"reason": "timeout"}
USAGE_DROPPED = (
    "the request failed before its response started, so the usage it reported is not recorded"
)

adapters = pytest.mark.parametrize("adapter", ["wsgi", "asgi"])


class Failed(RuntimeError):
    """What a handler raises that is not an answer to the caller."""


class Gone(OSError):
    """What a server raises when the caller's connection has closed."""


@dataclass
class Served:
    """One request through a middleware: its response, and what a handler saw on the way."""

    headers: dict[str, str] = field(default_factory=dict)
    failed: bool = False
    gone: bool = False
    # What the platform had been sent each time the handler flushed.
    at_flush: list[list[TrackedEvent]] = field(default_factory=list)
    request_id: str = ""


def serve(
    adapter: str, platform: Platform, fs: Client, steps: Sequence[str], *, gone: bool = False
) -> Served:
    """Run a handler that does ``steps`` in order, behind the sync or the async middleware.

    ``gone`` is a caller that left before the head of the response was written.
    """
    served = Served()

    def app(env: Any, start_response: Any) -> Any:
        context = fs_wsgi.get_context(env)
        assert context is not None
        served.request_id = context.request_id
        started = False
        for step in steps:
            if step == "track":
                context.track(NAME, PROPERTIES)
            elif step == "report":
                context.report(CALL)
            elif step == "start":
                start_response("200 OK", [])
                started = True
            elif step == "flush":
                assert fs.flush(5) is True
                served.at_flush.append(platform.tracked)
            elif step == "fail":
                raise Failed
        if not started:
            start_response("200 OK", [])
        return [b"ok"]

    async def async_app(request_scope: Any, receive: Any, send: Any) -> None:
        context = fs_asgi.get_context(request_scope)
        assert context is not None
        served.request_id = context.request_id
        started = False
        for step in steps:
            if step == "track":
                await context.track_async(NAME, PROPERTIES)
            elif step == "report":
                context.report(CALL)
            elif step == "start":
                await send({"type": "http.response.start", "status": 200, "headers": []})
                started = True
            elif step == "flush":
                assert await fs.flush_async(5) is True
                served.at_flush.append(platform.tracked)
            elif step == "fail":
                raise Failed
        if not started:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    class Closed(Exchange):
        async def send(self, message: dict[str, Any]) -> None:
            raise Gone("the connection is closed")

    try:
        if adapter == "wsgi":
            exchange = WSGIExchange()
            result = fs_wsgi.FartherShoreMiddleware(app, fs)(
                environ(platform, caller=CALLER), exchange.start_response
            )
            try:
                # A server that cannot write the head closes the body without reading it.
                if not gone:
                    b"".join(result)
            finally:
                result.close()  # type: ignore[attr-defined]
            served.headers = exchange.header_map()
        else:
            sent = Exchange()
            if gone:
                sent = Closed()
            middleware = fs_asgi.FartherShoreMiddleware(async_app, fs)
            asyncio.run(middleware(scope(platform, caller=CALLER), sent.receive, sent.send))
            served.headers = sent.headers
    except Failed:
        served.failed = True
    except Gone:
        served.gone = True
    return served


def names(events: list[TrackedEvent]) -> list[str]:
    return [event.name for event in events]


def slowly(platform: Platform, seconds: float = 0.05) -> Callable[[HTTPRequest], HTTPResponse]:
    """A platform that takes a moment over each event, so that not waiting for it shows."""

    def transport(request: HTTPRequest) -> HTTPResponse:
        if request.url == platform.report_url:
            time.sleep(seconds)
        return platform.transport(request)

    return transport


# ---- usage rides the response, an event never does -----------------------


@adapters
@pytest.mark.parametrize("steps", [["track", "report"], ["report", "track"]], ids=" then ".join)
def test_an_event_goes_on_its_own_call_when_the_request_reports_usage_too(
    platform: Platform, adapter: str, steps: list[str], warnings: list[str]
) -> None:
    fs = platform.client()
    served = serve(adapter, platform, fs, steps)
    assert fs.flush(5)

    # The response carries the usage and nothing of the event.
    assert platform.header_usage(served.headers) == {"calls": {"calls": 1}}
    payload = json.loads(served.headers["x-fs-metering"])
    assert "events" not in payload and "eventsVersion" not in payload
    (event,) = platform.tracked
    assert (event.name, event.properties) == (NAME, PROPERTIES)
    assert (event.subscriber_id, event.request_id) == ("org-1", served.request_id)
    assert platform.count(REPORTS_PATH) == 1
    assert platform.reports == []
    assert warnings == []


@adapters
def test_one_track_is_one_call(platform: Platform, adapter: str) -> None:
    fs = platform.client()
    serve(adapter, platform, fs, ["track", "track", "report", "track"])
    assert fs.close(5)
    assert len(platform.tracked) == 3
    assert platform.count(REPORTS_PATH) == 3
    assert [len(body["events"]) for body in platform.bodies[REPORTS_PATH]] == [1, 1, 1]


# ---- whatever becomes of the response ------------------------------------


@adapters
@pytest.mark.parametrize("reports", [False, True], ids=["no usage", "usage"])
def test_the_event_of_a_handler_that_fails_is_sent_and_its_usage_is_not(
    platform: Platform, adapter: str, reports: bool, warnings: list[str]
) -> None:
    fs = platform.client()
    steps = ["track", "fail"]
    if reports:
        steps.insert(1, "report")
    served = serve(adapter, platform, fs, steps)
    assert served.failed
    assert fs.flush(5)

    (event,) = platform.tracked
    assert (event.name, event.properties) == (NAME, PROPERTIES)
    assert (event.subscriber_id, event.request_id) == ("org-1", served.request_id)
    # One call carried it, and the usage went nowhere.
    assert platform.count(REPORTS_PATH) == 1
    assert platform.reports == []
    # Nothing is said about the event: only dropped usage is a warning.
    assert [warning.split(" (")[0] for warning in warnings] == [USAGE_DROPPED] * reports
    assert fs.close(5)
    assert len(platform.tracked) == 1


@adapters
@pytest.mark.parametrize("reports", [False, True], ids=["no usage", "usage"])
def test_an_event_tracked_once_the_response_has_started_is_sent(
    platform: Platform, adapter: str, reports: bool, warnings: list[str]
) -> None:
    fs = platform.client()
    steps = ["start", "track"]
    if reports:
        steps.insert(0, "report")
    served = serve(adapter, platform, fs, steps)
    assert fs.flush(5)

    assert names(platform.tracked) == [NAME]
    assert platform.tracked[0].request_id == served.request_id
    assert platform.count(REPORTS_PATH) == 1
    if reports:
        assert platform.header_usage(served.headers) == {"calls": {"calls": 1}}
    assert warnings == []


@adapters
@pytest.mark.parametrize("reports", [False, True], ids=["no usage", "usage"])
def test_an_event_is_sent_when_the_caller_left_before_the_response_began(
    platform: Platform, adapter: str, reports: bool
) -> None:
    fs = platform.client()
    steps = ["track"]
    if reports:
        steps.append("report")
    served = serve(adapter, platform, fs, steps, gone=True)
    # The async server says so by failing the send; the sync one closes the body unread.
    assert served.gone == (adapter == "asgi")
    assert fs.flush(5)

    (event,) = platform.tracked
    assert (event.name, event.request_id) == (NAME, served.request_id)
    assert fs.close(5)
    assert platform.count(REPORTS_PATH) == 1


# ---- flush and close wait for the send ------------------------------------


@adapters
def test_flush_inside_a_handler_waits_for_the_event(
    platform: Platform, adapter: str, warnings: list[str]
) -> None:
    fs = platform.client(http_client=slowly(platform))
    served = serve(adapter, platform, fs, ["track", "flush", "report", "track", "flush"])
    # Each flush returned with every event tracked before it at the platform.
    assert [names(events) for events in served.at_flush] == [[NAME], [NAME, NAME]]
    assert platform.header_usage(served.headers) == {"calls": {"calls": 1}}
    # The end of the response sends nothing a second time.
    assert fs.close(5)
    assert len(platform.tracked) == 2
    assert platform.count(REPORTS_PATH) == 2
    assert warnings == []


class Waiting:
    """A handler that tracks and then waits, its response not begun."""

    def __init__(self) -> None:
        self.tracked, self.release = threading.Event(), threading.Event()

    def wsgi(self, env: Any, start_response: Any) -> Any:
        context = fs_wsgi.get_context(env)
        assert context is not None
        context.track(NAME, PROPERTIES)
        self.tracked.set()
        assert self.release.wait(5)
        start_response("200 OK", [])
        return [b"ok"]

    async def asgi(self, request_scope: Any, receive: Any, send: Any) -> None:
        context = fs_asgi.get_context(request_scope)
        assert context is not None
        await context.track_async(NAME, PROPERTIES)
        self.tracked.set()
        assert await asyncio.to_thread(self.release.wait, 5)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def serving(self, adapter: str, platform: Platform, fs: Client) -> threading.Thread:
        """Start the request on a thread of its own, as a server does."""

        def request() -> None:
            if adapter == "wsgi":
                exchange = WSGIExchange()
                middleware = fs_wsgi.FartherShoreMiddleware(self.wsgi, fs)
                b"".join(middleware(environ(platform, caller=CALLER), exchange.start_response))
            else:
                sent = Exchange()
                asgi = fs_asgi.FartherShoreMiddleware(self.asgi, fs)
                asyncio.run(asgi(scope(platform, caller=CALLER), sent.receive, sent.send))

        thread = threading.Thread(target=request)
        thread.start()
        assert self.tracked.wait(5)
        return thread


@adapters
@pytest.mark.parametrize("wait", [Client.flush, Client.close], ids=["flush", "close"])
def test_flush_and_close_from_outside_a_handler_wait_for_its_event_and_not_its_response(
    platform: Platform, adapter: str, wait: Callable[..., bool], warnings: list[str]
) -> None:
    fs = platform.client(http_client=slowly(platform))
    waiting = Waiting()
    thread = waiting.serving(adapter, platform, fs)
    try:
        # The response has not started, and the event is at the platform all the same.
        assert wait(fs, 5) is True
        assert names(platform.tracked) == [NAME]
    finally:
        waiting.release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert fs.close(5) is True
    assert names(platform.tracked) == [NAME]
    assert platform.count(REPORTS_PATH) == 1
    assert warnings == []


@adapters
def test_flush_gives_up_at_its_timeout_and_the_event_still_arrives(
    platform: Platform, adapter: str
) -> None:
    answer = threading.Event()

    def held(request: HTTPRequest) -> HTTPResponse:
        if request.url == platform.report_url:
            assert answer.wait(5)
        return platform.transport(request)

    fs = platform.client(http_client=held)
    # The handler returned long before the platform answered.
    serve(adapter, platform, fs, ["track"])
    assert platform.tracked == []
    assert fs.flush(timeout=0) is False
    answer.set()
    assert fs.flush(5) is True
    assert names(platform.tracked) == [NAME]
    assert platform.count(REPORTS_PATH) == 1


# ---- events never delay usage ---------------------------------------------


@pytest.mark.parametrize("tracked_by", ["a request", "no request"])
def test_usage_reported_late_is_delivered_while_every_event_send_is_stuck(
    platform: Platform, tracked_by: str, warnings: list[str]
) -> None:
    stuck, answer = threading.Semaphore(0), threading.Event()

    def transport(request: HTTPRequest) -> HTTPResponse:
        # The platform takes usage at once and leaves every event unanswered.
        if request.url == platform.report_url and "events" in json.loads(request.body or b"{}"):
            stuck.release()
            assert answer.wait(10)
        return platform.transport(request)

    fs = platform.client(http_client=transport)
    events = 12

    async def app(request_scope: Any, receive: Any, send: Any) -> None:
        context = fs_asgi.get_context(request_scope)
        assert context is not None
        await send({"type": "http.response.start", "status": 200, "headers": []})
        signed = context.signed_context
        assert signed is not None
        waiting = []
        for _ in range(events):
            if tracked_by == "a request":
                await context.track_async(NAME)
            else:
                tracking = fs.track_async(
                    subscriber_id=signed.subscriber_id, report_url=context.report_url, name=NAME
                )
                waiting.append(asyncio.ensure_future(tracking))
        # Every thread that sends events is busy, and more events wait behind them.
        for _ in range(4):
            assert await asyncio.to_thread(stuck.acquire, timeout=5)
        result = await asyncio.wait_for(context.report_async(CALL), 5)
        assert result.transport == "post_stream"
        await send({"type": "http.response.body", "body": b"ok"})
        answer.set()
        await asyncio.gather(*waiting)

    sent = Exchange()
    try:
        middleware = fs_asgi.FartherShoreMiddleware(app, fs)
        asyncio.run(middleware(scope(platform, caller=CALLER), sent.receive, sent.send))
        assert [report.usage for report in platform.reports] == [{"calls": {"calls": 1}}]
    finally:
        answer.set()
    # Close waits for both, and shuts both sets of threads down.
    assert fs.close(10) is True
    assert len(platform.tracked) == events
    assert len(platform.reports) == 1
    assert warnings == []
