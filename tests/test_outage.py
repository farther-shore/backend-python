"""What a client does while the platform is down: customers must not pay for it."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import Clock, Platform
from farthershore_backend import (
    Client,
    Environment,
    EnvironmentKind,
    ErrorCode,
    FartherShoreError,
    HTTPRequest,
    HTTPResponse,
    _platform,
)
from farthershore_backend._http import PooledTransport

BOOTSTRAP = "/v1/runtime/bootstrap"
LIFETIME = 60


@pytest.fixture
def warm(platform: Platform, client: Client, clock: Clock) -> Client:
    """A client that holds a configuration whose refresh is due."""
    platform.overrides["refreshAfterSeconds"] = LIFETIME
    client.verify_request(platform.request(clock=clock))
    clock.advance(LIFETIME + 1)
    platform.calls.clear()
    return client


def code(client: Client, platform: Platform, clock: Clock, **sign: Any) -> str:
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(platform.request(clock=clock, **sign))
    return caught.value.code


def hanging(platform: Platform, client: Client, clock: Clock) -> list[float]:
    """Make the platform hang: each call uses up its whole deadline on the test clock."""
    deadlines: list[float] = []

    def hang(request: HTTPRequest) -> HTTPResponse:
        deadlines.append(request.timeout)
        clock.advance(request.timeout)
        raise TimeoutError("timed out")

    client._bootstrap._transport = hang
    return deadlines


class Blocked:
    """A platform that answers only when told, whatever timeout the call was given."""

    def __init__(self, platform: Platform, client: Client) -> None:
        self.started, self.answer = threading.Event(), threading.Event()
        self.calls = 0
        self._inner = platform.transport
        client._bootstrap._transport = self

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        self.calls += 1
        self.started.set()
        assert self.answer.wait(10)
        return self._inner(request)

    def finish(self) -> None:
        self.answer.set()
        for thread in loads():
            thread.join(5)


def loads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "farthershore-load"]


def test_the_deadlines_are_the_ones_every_sdk_uses() -> None:
    assert (_platform.REFRESH_DEADLINE, _platform.LOAD_DEADLINE) == (2, 10)
    assert (_platform.REFRESH_PAUSE, _platform.BOOTSTRAP_MAX_STALE) == (30, 300)


def test_a_due_refresh_holds_a_request_for_the_short_deadline_only(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever holds the call up: a name lookup, say, has no timeout of its own."""
    monkeypatch.setattr(_platform, "REFRESH_DEADLINE", 0.05)
    blocked = Blocked(platform, warm)
    started = time.monotonic()
    warm.verify_request(platform.request(clock=clock))
    assert time.monotonic() - started < 1
    # The load goes on, and later requests use what it brings.
    platform.overrides["routes"] = [{"id": "route_new"}]
    blocked.finish()
    warm.verify_request(platform.request(clock=clock, route_id="route_new"))
    assert blocked.calls == 1
    assert loads() == []


def test_an_async_request_is_held_no_longer(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_platform, "REFRESH_DEADLINE", 0.05)
    blocked = Blocked(platform, warm)
    started = time.monotonic()
    asyncio.run(warm.verify_request_async(platform.request(clock=clock)))
    assert time.monotonic() - started < 1
    blocked.finish()


def test_a_first_load_that_never_answers_is_refused_and_then_replaced(
    platform: Platform, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_platform, "LOAD_DEADLINE", 0.05)
    client = platform.client(_now=clock)
    blocked = Blocked(platform, client)
    started = time.monotonic()
    assert code(client, platform, clock) == ErrorCode.JWKS_UNAVAILABLE
    assert time.monotonic() - started < 1
    client._bootstrap._transport = platform.transport
    clock.advance(6)
    client.verify_request(platform.request(clock=clock))
    # What the first one brings in the end is too old to use.
    platform.fail[BOOTSTRAP] = HTTPResponse(status=401, body=b"")
    blocked.finish()
    client.verify_request(platform.request(clock=clock))
    assert loads() == []


def test_a_forced_load_that_joins_a_due_one_is_not_cut_short_by_it(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_platform, "REFRESH_DEADLINE", 0.05)
    blocked = Blocked(platform, warm)
    warm.verify_request(platform.request(clock=clock))
    platform.overrides["routes"] = [{"id": "route_new"}]
    timer = threading.Timer(0.2, blocked.answer.set)
    timer.start()
    warm.verify_request(platform.request(clock=clock, route_id="route_new"))
    timer.join()
    assert blocked.calls == 1


def test_a_newer_policy_version_on_a_known_route_waits_for_the_short_deadline_only(
    platform: Platform, client: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_platform, "REFRESH_DEADLINE", 0.05)
    platform.overrides["policyVersion"] = "before-release"
    client._bootstrap.get()
    blocked = Blocked(platform, client)
    started = time.monotonic()
    client.verify_request(platform.request(clock=clock))
    client.verify_request(platform.request(clock=clock))
    assert time.monotonic() - started < 1
    assert blocked.calls == 1
    blocked.finish()


def test_an_exception_of_any_kind_in_the_http_client_reaches_every_caller(
    platform: Platform, client: Client, clock: Clock
) -> None:
    class Halt(BaseException):
        pass

    gate = threading.Event()

    def halt(request: HTTPRequest) -> HTTPResponse:
        gate.wait(5)
        raise Halt

    client._bootstrap._transport = halt
    caught: list[BaseException] = []

    def work() -> None:
        try:
            client.verify_request(platform.request(clock=clock))
        except BaseException as error:
            caught.append(error)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    gate.set()
    for thread in threads:
        thread.join(5)
    assert [type(error) for error in caught] == [Halt] * 4
    client._bootstrap._transport = platform.transport
    client.verify_request(platform.request(clock=clock))


def test_a_process_out_of_threads_goes_on_with_the_configuration_it_has(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", refuse)
        warm.verify_request(platform.request(clock=clock))
        assert platform.count(BOOTSTRAP) == 0
    clock.advance(31)
    warm.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 1


FORKS = """
import os, threading
from conftest import Platform

platform = Platform()
client = platform.client()
started, inner = threading.Event(), platform.transport

def block(request):
    started.set()
    threading.Event().wait()

client._bootstrap._transport = block
threading.Thread(target=client._bootstrap.get, daemon=True).start()
started.wait()
client._bootstrap._flight._lock.acquire()
client._bootstrap._lock.acquire()
child = os.fork()
if child == 0:
    client._bootstrap._transport = inner
    client.verify_request(platform.request())
    os._exit(7)
_, status = os.waitpid(child, 0)
os._exit(os.waitstatus_to_exitcode(status))
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the system has no fork")
def test_a_worker_forked_during_a_load_starts_its_own() -> None:
    """The child has neither the thread that loads nor the ones that held a lock."""
    ran = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", FORKS],
        cwd=Path(__file__).parent,
        timeout=8,
        capture_output=True,
        text=True,
    )
    assert ran.returncode == 7, ran.stderr


def test_a_first_load_gets_ten_seconds(
    platform: Platform, client: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    deadlines = hanging(platform, client, clock)
    assert code(client, platform, clock) == ErrorCode.JWKS_UNAVAILABLE
    assert deadlines == [10]


def test_a_failed_refresh_is_not_tried_again_for_thirty_seconds(
    platform: Platform, warm: Client, clock: Clock
) -> None:
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    for _ in range(5):
        warm.verify_request(platform.request(clock=clock))
    clock.advance(29)
    warm.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 1
    clock.advance(2)
    warm.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 2
    del platform.fail[BOOTSTRAP]
    clock.advance(31)
    warm.verify_request(platform.request(clock=clock))
    clock.advance(LIFETIME - 1)
    warm.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 3


def test_during_the_pause_an_async_request_stays_on_the_event_loop(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.fail[BOOTSTRAP] = OSError("connection refused")

    async def main() -> None:
        await warm.verify_request_async(platform.request(clock=clock))

        def no_thread(*_: Any) -> None:
            raise AssertionError("left the event loop")

        monkeypatch.setattr(asyncio, "to_thread", no_thread)
        monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", no_thread)
        await warm.verify_request_async(platform.request(clock=clock))

    asyncio.run(main())
    assert platform.count(BOOTSTRAP) == 1


def test_the_grace_ends_after_five_minutes_and_then_every_load_gets_ten_seconds(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.advance(297)
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    warm.verify_request(platform.request(clock=clock))
    deadlines = hanging(platform, warm, clock)
    clock.advance(3)
    # The failure is seconds old, so it is answered again without a call.
    assert code(warm, platform, clock) == ErrorCode.JWKS_UNAVAILABLE
    assert deadlines == []
    # The thirty-second pause does not outlast the grace.
    clock.advance(3)
    assert code(warm, platform, clock) == ErrorCode.JWKS_UNAVAILABLE
    clock.advance(6)
    assert code(warm, platform, clock) == ErrorCode.JWKS_UNAVAILABLE
    assert deadlines == [10, 10]


@pytest.mark.parametrize(
    "answer",
    [
        HTTPResponse(status=200, body=b"<html>maintenance</html>"),
        HTTPResponse(status=200, body=b'{"business": {"id": "biz_te'),
        HTTPResponse(status=200, body=b""),
        HTTPResponse(status=200, body=b"{}"),
        HTTPResponse(status=200, body=b"[" * 200_000),
        HTTPResponse(status=302, body=b""),
        HTTPResponse(status=503, body=b""),
    ],
    ids=["html", "truncated", "empty", "not-a-configuration", "too-deep", "redirect", "503"],
)
def test_an_answer_that_is_no_configuration_is_a_failed_refresh(
    platform: Platform, warm: Client, clock: Clock, answer: HTTPResponse
) -> None:
    platform.fail[BOOTSTRAP] = answer
    for _ in range(3):
        warm.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 1


def test_a_number_no_float_can_hold_is_a_failed_refresh(
    platform: Platform, warm: Client, clock: Clock
) -> None:
    platform.overrides["refreshAfterSeconds"] = 10**400
    warm.verify_request(platform.request(clock=clock))


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_key_never_falls_back_even_if_the_platform_then_goes_down(
    platform: Platform, warm: Client, clock: Clock, status: int
) -> None:
    platform.fail[BOOTSTRAP] = HTTPResponse(status=status, body=b"")
    assert code(warm, platform, clock) == ErrorCode.INVALID_TOKEN
    clock.advance(6)
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    assert code(warm, platform, clock) == ErrorCode.INVALID_TOKEN
    del platform.fail[BOOTSTRAP]
    clock.advance(6)
    warm.verify_request(platform.request(clock=clock))


def test_a_key_rejected_by_a_forced_load_stops_a_client_whose_refresh_is_not_due(
    platform: Platform, clock: Clock
) -> None:
    platform.overrides.update(refreshAfterSeconds=3600, policyVersion="before-release")
    client = platform.client(_now=clock)
    client._bootstrap.get()
    platform.fail[BOOTSTRAP] = HTTPResponse(status=401, body=b"")
    # A known route under a newer policy version asks for the load.
    assert code(client, platform, clock) == ErrorCode.INVALID_TOKEN
    assert code(client, platform, clock) == ErrorCode.INVALID_TOKEN
    delivery = platform.sign_webhook("payment.failed", {}, at=clock.now)
    answer = client.handle_webhook("POST", delivery.headers, delivery.body)
    assert answer.body["error"] == ErrorCode.INVALID_TOKEN
    assert platform.count(BOOTSTRAP) == 2
    clock.advance(1800)
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    assert code(client, platform, clock) == ErrorCode.INVALID_TOKEN
    with pytest.raises(FartherShoreError):
        asyncio.run(client.verify_request_async(platform.request(clock=clock)))
    del platform.fail[BOOTSTRAP]
    clock.advance(6)
    client.verify_request(platform.request(clock=clock))


GHOST = Environment(id="env_ghost", slug="ghost", name="ghost", kind=EnvironmentKind.PREVIEW)
ASKING = [
    ({}, None),
    ({"route_id": "route_x"}, ErrorCode.ROUTE_UNKNOWN),
    ({"environment": GHOST}, ErrorCode.ENVIRONMENT_UNKNOWN),
]


@pytest.mark.parametrize(("sign", "unknown"), ASKING, ids=["policy", "route", "environment"])
def test_the_request_that_asked_for_a_load_is_refused_with_what_the_platform_decided(
    platform: Platform, clock: Clock, sign: dict[str, Any], unknown: ErrorCode | None
) -> None:
    def client() -> Client:
        platform.fail.clear()
        platform.overrides = {"policyVersion": "before-release"}
        made = platform.client(_now=clock)
        made._bootstrap.get()
        return made

    rejected = client()
    platform.fail[BOOTSTRAP] = HTTPResponse(status=403, body=b"")
    assert code(rejected, platform, clock, **sign) == ErrorCode.INVALID_TOKEN

    replaced = client()
    platform.overrides["backend"] = {"id": "be_other"}
    platform.overrides["backendIds"] = ["be_other"]
    assert code(replaced, platform, clock, **sign) == ErrorCode.ENVIRONMENT_MISMATCH

    # An outage decides nothing: the request is judged by the cached configuration.
    cut_off = client()
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    if unknown is None:
        cut_off.verify_request(platform.request(clock=clock, **sign))
    else:
        assert code(cut_off, platform, clock, **sign) == unknown


def test_a_load_forced_by_an_unknown_route_ignores_the_pause(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    warm.verify_request(platform.request(clock=clock))
    del platform.fail[BOOTSTRAP]
    platform.overrides["routes"] = [{"id": "route_new"}]
    context = warm.verify_request(platform.request(clock=clock, route_id="route_new"))
    assert context.route_id == "route_new"
    assert platform.count(BOOTSTRAP) == 2


def test_a_forced_load_gets_ten_seconds_and_keeps_its_own_limit(
    platform: Platform, client: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.verify_request(platform.request(clock=clock))
    deadlines = hanging(platform, client, clock)
    for _ in range(3):
        assert code(client, platform, clock, route_id="route_x") == ErrorCode.ROUTE_UNKNOWN
    assert deadlines == [10]
    assert code(client, platform, clock, route_id="route_y") == ErrorCode.ROUTE_UNKNOWN
    assert deadlines == [10, 10]


def test_requests_that_arrive_together_share_one_failed_refresh(
    platform: Platform, warm: Client, clock: Clock
) -> None:
    gate = threading.Event()

    def slow(request: HTTPRequest) -> HTTPResponse:
        platform.calls.append(BOOTSTRAP)
        gate.wait(5)
        raise OSError("connection refused")

    warm._bootstrap._transport = slow
    refused: list[Exception] = []

    def work() -> None:
        try:
            warm.verify_request(platform.request(clock=clock))
        except Exception as caught:
            refused.append(caught)

    threads = [threading.Thread(target=work) for _ in range(12)]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    gate.set()
    for thread in threads:
        thread.join()
    assert refused == []
    assert platform.count(BOOTSTRAP) == 1


def test_a_request_does_not_wait_out_the_longer_load_of_another(
    platform: Platform, warm: Client, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_platform, "REFRESH_DEADLINE", 0.05)
    started, gate = threading.Event(), threading.Event()

    def slow(request: HTTPRequest) -> HTTPResponse:
        platform.calls.append(BOOTSTRAP)
        started.set()
        gate.wait(5)
        raise OSError("connection refused")

    warm._bootstrap._transport = slow
    forced = threading.Thread(target=warm._bootstrap.refresh)
    forced.start()
    try:
        assert started.wait(5)
        warm.verify_request(platform.request(clock=clock))
        assert not gate.is_set()
        # The pause holds for the next one too.
        monkeypatch.setattr(_platform, "REFRESH_DEADLINE", 60)
        warm.verify_request(platform.request(clock=clock))
    finally:
        gate.set()
        forced.join()
    assert platform.count(BOOTSTRAP) == 1


@pytest.mark.parametrize("sent", [b"", b"HTTP/1.1 200 OK\r\nContent-Length: 9000\r\n\r\n"])
def test_the_default_client_gives_up_on_a_server_that_stops_answering(sent: bytes) -> None:
    """A real connection, on which the platform says nothing or a byte now and then."""
    stop = threading.Event()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.sendall(sent)
            while not stop.wait(0.05):
                if sent:
                    try:
                        connection.sendall(b" ")
                    except OSError:
                        return

    server = threading.Thread(target=serve)
    server.start()
    transport = PooledTransport()
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            transport(HTTPRequest("GET", url, timeout=0.2))
        assert time.monotonic() - started < 1
    finally:
        stop.set()
        server.join()
        listener.close()
        transport.close()
