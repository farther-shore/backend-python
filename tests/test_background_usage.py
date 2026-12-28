"""Usage that no request caused, held to the cases every backend SDK passes."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from conftest import load
from farthershore_backend import (
    BackgroundUsageResult,
    BackgroundUsageStopReason,
    Balance,
    Client,
    HTTPRequest,
    HTTPResponse,
    ReportError,
    Usage,
    UsageError,
)
from farthershore_backend._wire import hmac_base64url

CASES = load("background-usage.json")
KEY = "fsrt_test_background"
COUNTED = [{"status": 200, "body": {"accepted": True, "stop": False}}]


class Gateway:
    """Answers each call with the next response, and refuses any other call."""

    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self.answers = answers
        self.sent: list[HTTPRequest] = []

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        answer = self.answers[len(self.sent)]
        self.sent.append(request)
        return HTTPResponse(status=answer["status"], body=json.dumps(answer["body"]).encode())


def client(gateway: Gateway) -> Client:
    return Client._with_clock(
        now=lambda: 1_800_000_000.0,
        sleep=lambda _seconds: None,
        secret_key=KEY,
        http_client=gateway,
    )


def arguments(fields: dict[str, Any]) -> dict[str, Any]:
    """The Python arguments for a case's wire names. Building ``usage`` may raise."""
    return {
        "usage": Usage(
            meter=fields.get("meter"),
            values=fields.get("values"),
            dims=fields.get("dims"),
            properties=fields.get("properties"),
            units_consumed=fields.get("unitsConsumed"),
        ),
        "source": fields["source"],
        "subscriber_id": fields["subscriberId"],
        "report_url": fields.get("reportUrl", CASES["reportUrl"]),
        "event_id": fields["eventId"],
        "occurred_at": datetime.fromisoformat(fields["occurredAt"].replace("Z", "+00:00")),
    }


def names(cases: list[dict[str, Any]]) -> list[str]:
    return [case["name"] for case in cases]


@pytest.mark.parametrize("case", CASES["reports"], ids=names(CASES["reports"]))
def test_sends_the_shared_bodies(case: dict[str, Any]) -> None:
    gateway = Gateway(COUNTED)
    result = client(gateway).report_background_usage(**arguments(case["input"]))

    assert result == BackgroundUsageResult(stop=False)
    (request,) = gateway.sent
    assert request.url == CASES["reportUrl"]
    assert request.body is not None
    assert json.loads(request.body) == case["body"]
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.headers["x-fs-metering-sig"] == hmac_base64url(request.body, KEY)


@pytest.mark.parametrize("case", CASES["refused"], ids=names(CASES["refused"]))
def test_refuses_malformed_input(case: dict[str, Any]) -> None:
    gateway = Gateway(COUNTED)
    with pytest.raises(UsageError) as raised:
        client(gateway).report_background_usage(
            **arguments({**CASES["reports"][0]["input"], **case["change"]})
        )
    assert raised.value.code == case["code"]
    assert gateway.sent == []


@pytest.mark.parametrize("occurred_at", [datetime(2026, 12, 15, 12), "2026-12-15T12:00:00Z", None])
def test_refuses_a_time_without_a_zone(occurred_at: Any) -> None:
    gateway = Gateway(COUNTED)
    given = {**arguments(CASES["reports"][0]["input"]), "occurred_at": occurred_at}
    with pytest.raises(UsageError) as raised:
        client(gateway).report_background_usage(**given)
    assert raised.value.code == "invalid_background_usage"
    assert gateway.sent == []


@pytest.mark.parametrize("report_url", [None, 7, "https://", "http://[", "ftp://localhost/x"])
def test_refuses_an_address_that_is_not_one(report_url: Any) -> None:
    gateway = Gateway(COUNTED)
    given = {**arguments(CASES["reports"][0]["input"]), "report_url": report_url}
    with pytest.raises(UsageError) as raised:
        client(gateway).report_background_usage(**given)
    assert raised.value.code == "invalid_background_usage"
    assert gateway.sent == []


@pytest.mark.parametrize("case", CASES["answers"], ids=names(CASES["answers"]))
def test_reads_the_shared_answers(case: dict[str, Any]) -> None:
    gateway = Gateway(case["responses"])
    expected = case["result"]
    given = arguments(CASES["reports"][0]["input"])
    if expected["ok"]:
        reason = None
        if "stopReason" in expected:
            reason = BackgroundUsageStopReason(expected["stopReason"])
        balance = None
        if "balance" in expected:
            balance = Balance(**expected["balance"])
        assert client(gateway).report_background_usage(**given) == BackgroundUsageResult(
            stop=expected["stop"], stop_reason=reason, balance=balance
        )
    else:
        with pytest.raises(ReportError) as raised:
            client(gateway).report_background_usage(**given)
        assert raised.value.platform_code == expected.get("code")
        assert raised.value.platform_status == expected.get("status")
    assert len(gateway.sent) == len(case["responses"])
    assert len({request.body for request in gateway.sent}) == 1


def test_the_async_call_writes_the_time_in_utc() -> None:
    gateway = Gateway(COUNTED)
    given = arguments(CASES["reports"][0]["input"])
    given["occurred_at"] = given["occurred_at"].astimezone(timezone(timedelta(hours=3)))
    given["report_url"] = "http://localhost:8787/_fs/usage/reports"
    result = asyncio.run(client(gateway).report_background_usage_async(**given))
    assert result == BackgroundUsageResult(stop=False)
    assert gateway.sent[0].body is not None
    assert json.loads(gateway.sent[0].body) == CASES["reports"][0]["body"]


def test_close_waits_for_an_async_report_no_thread_has_picked_up() -> None:
    sent: list[str] = []

    def gateway(request: HTTPRequest) -> HTTPResponse:
        sent.append(request.url)
        return HTTPResponse(status=200, body=json.dumps(COUNTED[0]["body"]).encode())

    fs = Client(secret_key=KEY, http_client=gateway)
    fields = arguments(CASES["reports"][0]["input"])
    busy, free = threading.Event(), threading.Event()

    async def report() -> BackgroundUsageResult:
        for _ in range(4):
            fs._submit(lambda: (busy.set(), free.wait(5)))
        assert await asyncio.to_thread(busy.wait, 5)
        sending = asyncio.ensure_future(fs.report_background_usage_async(**fields))
        await asyncio.sleep(0)
        assert await fs.close_async(timeout=0) is False
        assert fields["report_url"] not in sent
        free.set()
        return await sending

    assert asyncio.run(report()) == BackgroundUsageResult(stop=False)
    assert fs.close(timeout=5) is True


def test_close_waits_for_a_report_being_sent() -> None:
    sending, answer = threading.Event(), threading.Event()

    def gateway(_request: HTTPRequest) -> HTTPResponse:
        sending.set()
        assert answer.wait(5)
        return HTTPResponse(status=200, body=json.dumps(COUNTED[0]["body"]).encode())

    fs = Client(secret_key=KEY, http_client=gateway)
    fields = CASES["reports"][0]["input"]
    with ThreadPoolExecutor() as worker:
        report = worker.submit(lambda: fs.report_background_usage(**arguments(fields)))
        assert sending.wait(5)
        assert fs.close(timeout=0) is False
        answer.set()
        assert report.result(timeout=5) == BackgroundUsageResult(stop=False)
    assert fs.close(timeout=0) is True
