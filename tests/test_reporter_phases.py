"""Shared transition vectors and an independent seeded reporter model."""

import json
import random
from typing import Any

import pytest

from conftest import load
from farthershore_backend import Usage
from farthershore_backend import _names as n
from farthershore_backend._errors import ReportError
from farthershore_backend._product_costs import ProductCostError
from farthershore_backend._product_events import ProductEventError
from farthershore_backend._usage import Reporter, ReportResult

SUBSCRIBER = "sub_1"


class Harness:
    def __init__(self) -> None:
        self.open = True
        self.fail = False
        self.headers: dict[str, str] = {}
        self.deliveries: list[Any] = []
        self.pending: list[Any] = []
        self.warnings: list[str] = []
        # The events the reporter sent, each on a call of its own.
        self.posted: list[dict[str, Any]] = []
        self.index = 0
        self.reporter = Reporter(
            secret_key="test-secret",
            method="GET",
            path="/",
            response=self,
            deliver=lambda measurements, units: self.deliveries.append((measurements, units)),
            submit=lambda run: run(),
            submit_event=lambda run: run(),
            post_events=self.posted.extend,
            subscriber_id=SUBSCRIBER,
            on_warn=lambda message: self.warnings.append(message.split()[1]),
        )

        self.sign = self.reporter._compute_headers
        self.reporter._compute_headers = self.compute_headers  # type: ignore[method-assign]

    def compute_headers(self, body: bytes) -> dict[str, str]:
        if self.fail:
            self.fail = False
            return {}
        return self.sign(body)

    def is_open(self) -> bool:
        return self.open

    def set(self, headers: Any) -> bool:
        self.headers = dict(headers)
        return True

    def step(self, op: str) -> dict[str, Any]:
        outcome = "ok"
        self.index += 1
        try:
            if op == "track":
                self.reporter.track("a")
            elif op == "cost":
                self.reporter.cost("a", quantities={"tokens": 1})
            elif op in ("report_in_band", "report_after_close"):
                if op == "report_after_close":
                    self.open = False
                result = self.reporter.prepare([Usage(meter=f"m{self.index}", values={"n": 1})])
                if not isinstance(result, ReportResult):
                    self.pending.append(result)
            elif op == "post_stream_flush":
                for run in self.pending:
                    run()
                self.pending = []
            elif op == "headers_close":
                self.open = False
            elif op == "finish":
                self.open = False
                self.reporter.finish()
            elif op == "stamp_failure_next":
                self.fail = True
        except (ProductEventError, ProductCostError) as error:
            assert "events.sign" in str(error) and "events.send" in str(error)
            outcome = error.code.value
        except ReportError:
            outcome = "report_failed"
        payload = json.loads(self.headers.get(n.HEADER_METERING, "{}"))
        return {
            "phase": self.reporter._phase,
            "outcome": outcome,
            "header": bool(self.headers),
            "usage": len(payload.get("measurements", [])),
            "costs": len(payload.get("costs", [])),
            "eventsPosted": len(self.posted),
            "token": n.HEADER_METERING_TOKEN in self.headers,
            "deliveries": len(self.deliveries),
            "deliveryAnalytics": len(payload.get("events", []))
            + sum(
                len(m.get("events", [])) + len(m.get("costs", []))
                for batch, _ in self.deliveries
                for m in batch
            ),
            "warnings": list(self.warnings),
        }


@pytest.mark.parametrize(
    "case", load("reporter-phases.json")["cases"], ids=lambda case: case["name"]
)
def test_shared_reporter_phase_vectors(case: Any) -> None:
    harness = Harness()
    for step in case["steps"]:
        assert harness.step(step["op"]) == step["expected"], step["op"]


class Model:
    def __init__(self) -> None:
        self.phase = "open"
        self.closed = False
        self.fail = False
        # An event is never held: it is sent when it is tracked, in every phase.
        self.held = 0
        self.counts = {"usage": 0, "costs": 0}
        self.posted = 0
        self.deliveries = 0
        self.warnings: list[str] = []

    def step(self, op: str) -> dict[str, Any]:
        outcome = "ok"
        if op == "stamp_failure_next":
            self.fail = True
        elif op in ("headers_close", "finish"):
            self.closed = True
            if op == "finish" and self.phase != "stamped" and self.held:
                self.warnings.append("costs")
                self.held = 0
        elif op == "track":
            self.posted += 1
        elif op == "cost":
            if self.closed or self.phase not in ("open", "stamped"):
                outcome = "invalid_batch"
            elif self.phase == "stamped" and self.fail:
                self.fail = False
                outcome = "invalid_batch"
            else:
                self.held += 1
                if self.phase == "stamped":
                    self.counts["costs"] = self.held
        elif op == "post_stream_flush":
            if self.phase == "post_stream_pending":
                self.phase = "finalized"
                self.deliveries += 1
        else:
            if op == "report_after_close":
                self.closed = True
            if not self.closed and self.phase in ("open", "stamped") and not self.fail:
                self.phase = "stamped"
                self.counts["usage"] += 1
                self.counts["costs"] = self.held
            else:
                if not self.closed and self.phase in ("open", "stamped"):
                    self.fail = False
                if self.phase in ("stamped", "finalized"):
                    outcome = "report_failed"
                else:
                    self.phase = "post_stream_pending"
        return dict(
            phase=self.phase,
            outcome=outcome,
            header=bool(self.counts["usage"]),
            **self.counts,
            eventsPosted=self.posted,
            token=bool(self.counts["usage"]),
            deliveries=self.deliveries,
            deliveryAnalytics=0,
            warnings=list(self.warnings),
        )


def test_seeded_reporter_phase_model() -> None:
    rng = random.Random(2056)
    ops = (
        "track",
        "cost",
        "report_in_band",
        "report_after_close",
        "headers_close",
        "finish",
        "post_stream_flush",
        "stamp_failure_next",
    )
    for _ in range(100):
        harness, model = Harness(), Model()
        commands = [rng.choice(ops) for _ in range(rng.randint(1, 25))]
        for op in commands:
            assert harness.step(op) == model.step(op), commands
        assert model.posted == commands.count("track"), commands


def test_pending_reports_share_delivery_failure() -> None:
    harness = Harness()
    harness.open = False

    def fail(measurements: Any, units: Any) -> None:
        raise ReportError("transport refused")

    harness.reporter._deliver = fail
    first = harness.reporter.prepare([Usage(meter="a", values={"n": 1})])
    second = harness.reporter.prepare([Usage(meter="b", values={"n": 2})])
    assert callable(first) and callable(second)
    for run in (first, second):
        with pytest.raises(ReportError, match="transport refused"):
            run()


def test_raising_logger_cannot_strand_joined_reports() -> None:
    """The delivery outcome is published before the warning is logged."""
    import threading

    failure = ReportError("not recorded")

    def deliver(measurements: Any, units: Any) -> None:
        raise failure

    def raising_warn(message: str) -> None:
        raise RuntimeError("log sink unavailable")

    harness = Harness()
    harness.open = False
    reporter = Reporter(
        secret_key="test-secret",
        method="GET",
        path="/",
        response=harness,
        deliver=deliver,
        submit=lambda run: run(),
        submit_event=lambda run: run(),
        post_events=harness.posted.extend,
        subscriber_id=SUBSCRIBER,
        on_warn=raising_warn,
    )
    first = reporter.prepare([Usage(meter="a", values={"n": 1})])
    second = reporter.prepare([Usage(meter="b", values={"n": 1})])
    assert callable(first) and callable(second)
    with pytest.raises(ReportError) as caught:
        first()
    assert caught.value is failure
    outcome: list[BaseException] = []

    def join() -> None:
        try:
            second()
        except BaseException as error:
            outcome.append(error)

    waiter = threading.Thread(target=join, daemon=True)
    waiter.start()
    waiter.join(5)
    assert not waiter.is_alive(), "a joined report waited forever"
    assert outcome == [failure]


@pytest.mark.parametrize("asynchronous", [False, True])
def test_stream_meter_raising_warning_preserves_joined_delivery_error(asynchronous: bool) -> None:
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from farthershore_backend._stream_meter import StreamMeter

    entered = threading.Event()
    release = threading.Event()
    failure = ReportError("delivery failed")
    meter: StreamMeter
    observed: list[Exception] = []

    def deliver(measurements: Any, units: Any) -> None:
        entered.set()
        assert release.wait(5)
        raise failure

    def warn(message: str) -> None:
        # Fail promptly on the old code instead of blocking on reentry.
        assert meter._finished.is_set()
        # Reentry proves the meter's terminal outcome was published first.
        try:
            meter.end()
        except ReportError as error:
            observed.append(error)
        raise RuntimeError("builder logger failed")

    harness = Harness()
    harness.open = False
    with ThreadPoolExecutor(max_workers=3) as pool:
        reporter = Reporter(
            secret_key="test-secret",
            method="GET",
            path="/",
            response=harness,
            deliver=deliver,
            submit=pool.submit,
            submit_event=pool.submit,
            post_events=harness.posted.extend,
            subscriber_id=SUBSCRIBER,
            on_warn=warn,
        )
        meter = StreamMeter(reporter, None)
        meter.add(Usage(meter="a", values={"n": 1}))

        def end() -> None:
            try:
                meter.end()
            except Exception as error:
                observed.append(error)

        async def run() -> None:
            first = asyncio.create_task(meter.end_async())
            assert await asyncio.to_thread(entered.wait, 5)
            joined = asyncio.create_task(meter.end_async())
            await asyncio.sleep(0)
            release.set()
            outcomes = await asyncio.gather(first, joined, return_exceptions=True)
            assert all(error is failure for error in outcomes)

        if asynchronous:
            asyncio.run(run())
        else:
            first = pool.submit(end)
            assert entered.wait(5)
            joined = pool.submit(end)
            release.set()
            first.result(5)
            joined.result(5)
        with pytest.raises(ReportError) as caught:
            meter.end()
        assert caught.value is failure
    assert observed and all(error is failure for error in observed)


def test_analytics_needs_only_behavioral_reporter_seam() -> None:
    from collections.abc import Callable

    from farthershore_backend._request_analytics import RequestAnalytics

    stamped: list[list[dict[str, Any]]] = []

    class ReporterSeam:
        def stamp_analytics(self, prepare: Callable[[], list[dict[str, Any]]]) -> bool:
            stamped.append(prepare())
            return True

    posted: list[dict[str, Any]] = []
    analytics = RequestAnalytics(ReporterSeam(), None, posted.extend, lambda run: run(), SUBSCRIBER)
    # An event goes to its sender and never to the response; a cost is the reverse.
    analytics.track("a", at=1, dedupe_key="one")
    assert [event["name"] for event in posted] == ["a"]
    assert stamped == []
    analytics.cost("a", quantities={"tokens": 1})
    assert len(stamped) == 1 and len(posted) == 1


def test_finish_waits_for_cost_preparation_and_commit() -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    harness = Harness()
    entered = threading.Event()
    release = threading.Event()
    finish_started = threading.Event()
    finished = threading.Event()
    create = harness.reporter._analytics._cost_factory.create

    def blocked_create(*args: Any, **kwargs: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(5)
        return create(*args, **kwargs)

    harness.reporter._analytics._cost_factory.create = blocked_create  # type: ignore[method-assign]

    def finish() -> None:
        finish_started.set()
        harness.reporter.finish()
        finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        costed = pool.submit(harness.reporter.cost, "a", quantities={"tokens": 1})
        assert entered.wait(5)
        completion = pool.submit(finish)
        assert finish_started.wait(5)
        assert not finished.is_set()
        release.set()
        costed.result(5)
        completion.result(5)
    assert harness.reporter._analytics.costs == []
    assert harness.warnings == ["costs"]
