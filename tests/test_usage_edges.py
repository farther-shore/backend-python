from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any

import pytest

from conftest import CALLER, Clock, Platform
from farthershore_backend import (
    Client,
    ErrorCode,
    HTTPRequest,
    ReportError,
    Transport,
    Usage,
    UsageError,
    _wire,
)
from farthershore_backend.asgi import FartherShoreMiddleware, get_context
from farthershore_backend.testing import service
from farthershore_backend.wsgi import FartherShoreMiddleware as WSGIMiddleware
from farthershore_backend.wsgi import get_context as wsgi_context
from test_asgi import Exchange, run, scope
from test_usage import CALL, stamped, verified


@pytest.mark.parametrize(
    "fields",
    [
        {"meter": "constructor", "values": {"calls": 1}},
        {"meter": "calls", "values": {"__proto__": 1}},
        {"meter": "calls", "values": {"hasOwnProperty": 1}},
    ],
)
def test_names_the_platform_cannot_store_are_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(UsageError) as caught:
        Usage(**fields)
    assert caught.value.code is ErrorCode.INVALID_METER_KEY
    assert caught.value.status is None


def test_one_request_reports_at_most_fifty_meters(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.report(*(Usage(meter=f"meter_{index}", values={"n": 1}) for index in range(50)))
    with pytest.raises(UsageError):
        context.report(Usage(meter="meter_50", values={"n": 1}))
    assert len(stamped(platform, state)["measurements"]) == 50


def test_a_meter_named_twice_is_delivered_as_one_measurement(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    state.start()
    context.report(
        Usage(meter="tokens", values={"output": 2}),
        Usage(meter="tokens", values={"output": 3, "input": 1}),
    )
    assert platform.bodies["/_fs/usage/reports"][-1]["measurements"] == [
        {"meter": "tokens", "values": {"input": 1, "output": 5}}
    ]


def test_a_total_too_large_to_be_exact_is_refused(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.report(Usage(meter="bytes", values={"bytes": 2**53 - 1}))
    with pytest.raises(UsageError):
        context.report(Usage(meter="bytes", values={"bytes": 1}))
    with pytest.raises(UsageError):
        context.report(Usage(meter="split", values={"read": 2**53 - 1, "written": 1}))
    assert stamped(platform, state)["rawDimsUnits"] == {"bytes": 2**53 - 1}


def test_units_alone_can_follow_the_response(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    state.start()
    result = context.report(Usage(units_consumed={"usd": "1"}))
    assert result.transport is Transport.POST_STREAM
    (event,) = platform.bodies["/_fs/usage/reports"]
    assert (event["meters"], event["unitsConsumed"]) == ({}, {"usd": "1"})
    assert not event.keys() & {"measurements", "measurementsVersion"}
    (report,) = platform.reports
    assert (report.usage, report.units_consumed) == ({}, {"usd": "1"})


def test_discard_drops_usage_stamped_for_a_response_never_sent(
    platform: Platform, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    client = platform.client(_now=clock)
    context, state = verified(platform, client, clock)
    context.report(CALL)
    meter = context.meter_stream()
    meter.add(Usage(meter="tokens", values={"output": 4}))
    state.start()
    context.discard()
    context.finish()
    with pytest.raises(ReportError):
        meter.end()
    assert client.close() is True
    assert platform.reports == []
    dropped = [record for record in caplog.records if "is not recorded" in record.getMessage()]
    assert len(dropped) == 1


def test_asgi_usage_is_dropped_when_the_app_fails_before_responding(platform: Platform) -> None:
    client = platform.client()
    contexts: list[Any] = []

    async def app(scope_: Any, receive: Any, send: Any) -> None:
        context = get_context(scope_)
        contexts.append(context)
        context.report(CALL)
        context.meter_stream().add(Usage(meter="tokens", values={"output": 3}))
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run(FartherShoreMiddleware(app, client), scope(platform, caller=CALLER), Exchange())
    assert platform.reports == []
    later = contexts[0].report(Usage(meter="calls", values={"calls": 2}))
    assert later.transport == Transport.POST_STREAM
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"calls": {"calls": 2}}]


def test_asgi_usage_is_dropped_when_the_app_never_responds(platform: Platform) -> None:
    client = platform.client()

    async def app(scope_: Any, receive: Any, send: Any) -> None:
        get_context(scope_).meter_stream().add(Usage(meter="tokens", values={"output": 3}))

    run(FartherShoreMiddleware(app, client), scope(platform, caller=CALLER), Exchange())
    assert client.close() is True
    assert platform.reports == []


def test_wsgi_usage_is_dropped_when_the_app_fails_before_responding(platform: Platform) -> None:
    client = platform.client()

    contexts: list[Any] = []

    def app(environ: Any, start_response: Any) -> Any:
        context = wsgi_context(environ)
        contexts.append(context)
        context.report(CALL)
        context.meter_stream().add(Usage(meter="tokens", values={"output": 3}))
        raise RuntimeError("boom")

    headers = platform.sign("POST", "/v1/echo", caller=CALLER)
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/v1/echo",
        "QUERY_STRING": "",
        **{"HTTP_" + name.upper().replace("-", "_"): value for name, value in headers.items()},
    }
    started: list[Any] = []
    with pytest.raises(RuntimeError):
        list(WSGIMiddleware(app, client)(environ, lambda *args: started.append(args)))
    assert started == []
    assert platform.reports == []
    assert (
        contexts[0].report(Usage(meter="calls", values={"calls": 2})).transport
        == Transport.POST_STREAM
    )
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"calls": {"calls": 2}}]


def test_a_cancelled_report_is_still_delivered(platform: Platform, clock: Clock) -> None:
    release = threading.Event()
    real = platform.transport

    def slow(request: Any) -> Any:
        if request.url.endswith("/_fs/usage/reports"):
            release.wait(5)
        return real(request)

    client = platform.client(_now=clock, http_client=slow)
    context, state = verified(platform, client, clock)
    state.start()

    async def main() -> None:
        task = asyncio.ensure_future(
            context.report_async(Usage(meter="tokens", values={"output": 2}))
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()

    asyncio.run(main())
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output": 2}}]


def test_usage_reported_after_close_is_still_delivered(platform: Platform, clock: Clock) -> None:
    client = platform.client(_now=clock)
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    meter.add(Usage(meter="tokens", values={"output": 2}))
    state.start()
    assert client.close() is True

    async def main() -> None:
        assert (await meter.end_async()).transport == Transport.POST_STREAM

    asyncio.run(main())
    assert [report.usage for report in platform.reports] == [{"tokens": {"output": 2}}]


def test_a_meter_ended_from_two_places_reports_once(platform: Platform, clock: Clock) -> None:
    client = platform.client(_now=clock)
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    meter.add(Usage(meter="tokens", values={"output": 2}))
    state.start()

    async def main() -> None:
        results = await asyncio.gather(
            meter.end_async(), asyncio.to_thread(meter.end), meter.end_async()
        )
        assert {result.transport for result in results} == {Transport.POST_STREAM}

    asyncio.run(main())
    assert len(platform.reports) == 1


def test_the_test_kit_reads_usage_the_way_the_platform_does(platform: Platform) -> None:
    payload = json.dumps(
        {
            "requestId": "req_1",
            "subscriptionId": "sub_1",
            "measurements": [
                {"meter": "tokens", "values": {"output": 2}},
                {"meter": "tokens", "values": {"output": 3, "input": 1}},
            ],
        }
    ).encode()

    def post(body: bytes, signed: bytes | None = None) -> int:
        return platform.transport(
            HTTPRequest(
                "POST",
                platform.report_url,
                headers={
                    "Authorization": f"Bearer {platform.secret_key}",
                    "x-fs-metering-sig": _wire.hmac_base64url(signed or body, platform.secret_key),
                },
                body=body,
            )
        ).status

    assert post(payload) == 202
    assert platform.reports[-1].usage == {"tokens": {"output": 5, "input": 1}}
    empty = json.dumps({"requestId": "req_2", "subscriptionId": "sub_1", "measurements": []})
    assert post(empty.encode()) == 422
    assert post(payload, signed=b"other") == 422
    assert len(platform.reports) == 1


def test_the_test_kit_service_caller_names_its_service_account(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(caller=service("org_1", "sa_1", "key_1"), clock=clock)
    context = client.verify_request(request)
    assert context.principal is not None
    assert context.principal.subject.service_account_id == "sa_1"
    assert context.signed_context is not None
    assert context.signed_context.service_account_id == "sa_1"
    assert client._bootstrap.get().metering.per_event_max == 1_000_000_000


def test_a_stream_meter_refuses_usage_over_the_limits_when_it_is_added(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    for index in range(50):
        meter.add(Usage(meter=f"meter_{index}", values={"n": 1}))
    with pytest.raises(UsageError):
        meter.add(Usage(meter="meter_50", values={"n": 1}))
    with pytest.raises(UsageError):
        meter.add(Usage(meter="meter_0", values={"n": 2**53 - 2, "other": 1}))
    meter.end()
    assert len(stamped(platform, state)["measurements"]) == 50


def test_a_usage_keeps_the_maps_it_was_built_with() -> None:
    units = {"credits": "1"}
    values = {"input_tokens": 3}
    usage = Usage(meter="model_usage", values=values, units_consumed=units)
    units["credits"] = "1.0000000001"
    values["input_tokens"] = -5
    assert dict(usage.units_consumed or {}) == {"credits": "1"}
    assert dict(usage.values or {}) == {"input_tokens": 3}
    with pytest.raises(TypeError):
        usage.units_consumed["credits"] = "2"  # type: ignore[index]


@pytest.mark.parametrize("status, attempts", [(400, 1), (503, 4), (200, 1)])
def test_abandoned_post_stream_delivery_warns_once(
    platform: Platform, clock: Clock, caplog: pytest.LogCaptureFixture, status: int, attempts: int
) -> None:
    from test_usage import unavailable

    entered, release = threading.Event(), threading.Event()
    real = platform.transport
    sent = 0

    def transport(request: Any) -> Any:
        nonlocal sent
        if request.url.endswith("/_fs/usage/reports"):
            sent += 1
            entered.set()
            assert release.wait(5)
            if status != 200:
                return unavailable(status)
        return real(request)

    client = platform.client(_now=clock, _sleep=lambda _: None, http_client=transport)
    context, state = verified(platform, client, clock)
    state.start()
    caplog.set_level(logging.WARNING, logger="farthershore_backend")

    async def main() -> None:
        task = asyncio.create_task(context.report_async(CALL))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(client.close)
        await asyncio.sleep(0)

    asyncio.run(main())
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "farthershore_backend" and record.levelno == logging.WARNING
    ]
    assert sent == attempts
    expected = []
    if status != 200:
        expected = ["post_stream usage delivery failed: unavailable"]
    assert warnings == expected


@pytest.mark.parametrize("status, attempts", [(400, 1), (503, 4), (0, 4), (200, 1)])
def test_automatic_finish_delivery_has_one_code_only_warning(
    platform: Platform, clock: Clock, caplog: pytest.LogCaptureFixture, status: int, attempts: int
) -> None:
    from test_usage import unavailable

    real = platform.transport
    sent = 0

    def transport(request: Any) -> Any:
        nonlocal sent
        if request.url.endswith("/_fs/usage/reports"):
            sent += 1
            if status == 0:
                raise OSError("raw transport detail: secret")
            if status != 200:
                return unavailable(status)
        return real(request)

    logger = logging.getLogger("configured_finish_logger")
    caplog.set_level(logging.WARNING, logger=logger.name)
    client = platform.client(
        _now=clock, _sleep=lambda _: None, http_client=transport, logger=logger
    )
    context, state = verified(platform, client, clock)
    context.meter_stream().add(CALL)
    state.start()
    context.finish()
    assert client.close()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert sent == attempts
    expected = []
    if status != 200:
        code = "unavailable"
        if status == 0:
            code = "delivery_failed"
        expected = [f"post_stream usage delivery failed: {code}"]
    assert [record.getMessage() for record in warnings] == expected
    assert all(record.name == logger.name for record in warnings)


def test_automatic_finish_validation_has_one_code_only_warning(
    platform: Platform, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger("configured_finish_logger")
    caplog.set_level(logging.WARNING, logger=logger.name)
    client = platform.client(_now=clock, logger=logger)
    context, _ = verified(platform, client, clock)
    context.report(*(Usage(meter=f"meter_{index}", values={"n": 1}) for index in range(50)))
    context.meter_stream().add(CALL)
    context.finish()
    assert client.close()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == [
        "stream usage was not recorded: invalid_meter_value"
    ]
    assert all(record.name == logger.name for record in warnings)
    assert platform.reports == []


def test_automatic_finish_already_stamped_has_one_code_only_warning(
    platform: Platform, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger("configured_finish_logger")
    caplog.set_level(logging.WARNING, logger=logger.name)
    client = platform.client(_now=clock, logger=logger)
    context, state = verified(platform, client, clock)
    context.report(CALL)
    context.meter_stream().add(CALL)
    state.start()
    context.finish()
    assert client.close()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == [
        "stream usage was not recorded: not_recorded"
    ]
    assert all(record.name == logger.name for record in warnings)
    assert platform.reports == []


def test_failed_delivery_warning_runs_after_settlement_and_can_reenter_close(
    platform: Platform, clock: Clock
) -> None:
    from test_usage import unavailable

    observations: list[bool] = []
    real = platform.transport
    client: Client

    class RaisingLogger(logging.Logger):
        def warning(self, message: Any, *args: Any, **kwargs: Any) -> None:
            assert not client._pending
            assert context._meter is not None
            assert context._meter._finished.is_set()
            observations.append(client.close(timeout=0.01))
            raise RuntimeError("builder warning failed")

    def transport(request: Any) -> Any:
        if request.url.endswith("/_fs/usage/reports"):
            return unavailable(400)
        return real(request)

    client = platform.client(_now=clock, http_client=transport, logger=RaisingLogger("builder"))
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    meter.add(CALL)
    state.start()
    context.finish()
    assert client.close()
    assert observations == [True]
    with pytest.raises(ReportError):
        meter.end()
