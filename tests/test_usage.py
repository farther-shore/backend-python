from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from conftest import CALLER, Clock, Platform
from farthershore_backend import (
    Client,
    Context,
    ErrorCode,
    HTTPRequest,
    HTTPResponse,
    IncomingRequest,
    ReportError,
    Transport,
    Usage,
    UsageError,
    _wire,
)
from farthershore_backend.adapter import ResponseState

CALL = Usage(meter="calls", values={"calls": 1})


def verified(
    platform: Platform, client: Client, clock: Clock, *, response: Any = "new", **sign: Any
) -> tuple[Context, ResponseState | None]:
    state = response
    if response == "new":
        state = ResponseState()
    request = platform.request(caller=CALLER, clock=clock, **sign)
    context = client.verify_request(
        IncomingRequest(
            method=request.method,
            path=request.path,
            raw_query=request.raw_query,
            headers=request.headers,
            body=request.body,
            response=state,
        )
    )
    return context, state


def stamped(platform: Platform, state: ResponseState) -> dict[str, Any]:
    headers = state.start()
    assert platform.header_usage(headers) is not None, headers
    return json.loads(headers["x-fs-metering"])


def test_response_headers_cannot_be_set_once_the_response_started() -> None:
    state = ResponseState()
    assert state.is_open() is True
    assert state.set({"a": "1"}) is True
    assert state.start() == {"a": "1"}
    assert state.is_open() is False
    assert state.set({"b": "2"}) is False
    assert state.start() == {"a": "1"}


def test_usage_before_the_response_rides_the_headers(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock, target="/v1/echo?x=1")
    calls = len(platform.calls)
    assert context.report(CALL).transport == Transport.RESPONSE_HEADERS
    assert len(platform.calls) == calls
    headers = state.start()
    payload = headers["x-fs-metering"]
    assert payload == (
        '{"method":"POST","path":"/v1/echo","rawDimsUnits":{"calls":1},'
        '"measurementsVersion":1,"measurements":[{"meter":"calls","values":{"calls":1}}]}'
    )
    assert headers["x-fs-metering-token"] == platform.secret_key
    assert headers["x-fs-metering-sig"] == _wire.hmac_base64url(
        payload.encode(), platform.secret_key
    )
    assert platform.reports == []


def test_header_payload_orders_keys_and_sums_meters(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.report(
        Usage(
            meter="tokens",
            values={"output_tokens": 5, "input_tokens": 7},
            dims={"tier": "pro", "model": "m"},
        ),
        Usage(meter="calls", values={"calls": 1}, dims={"model": "m", "tier": "pro"}),
        Usage(units_consumed={"credits": "1.5"}),
    )
    payload = state.start()["x-fs-metering"]
    assert payload == (
        '{"method":"POST","path":"/v1/echo","rawDimsUnits":{"calls":1,"tokens":12},'
        '"measurementsVersion":1,"measurements":['
        '{"meter":"tokens","values":{"input_tokens":7,"output_tokens":5},'
        '"dims":{"model":"m","tier":"pro"}},'
        '{"meter":"calls","values":{"calls":1},"dims":{"model":"m","tier":"pro"}}],'
        '"unitsConsumed":{"credits":"1.5"}}'
    )


def test_reports_before_the_response_accumulate(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.report(CALL)
    context.report(
        Usage(meter="tokens", values={"output_tokens": 3}), Usage(units_consumed={"usd": "0.25"})
    )
    context.report(Usage(units_consumed={"usd": "0.75"}))
    payload = stamped(platform, state)
    assert payload["rawDimsUnits"] == {"calls": 1, "tokens": 3}
    assert [m["meter"] for m in payload["measurements"]] == ["calls", "tokens"]
    assert payload["unitsConsumed"] == {"usd": "1"}


def test_units_only_report(platform: Platform, client: Client, clock: Clock) -> None:
    context, state = verified(platform, client, clock)
    context.report(Usage(units_consumed={"credits": "7.5"}))
    assert state.start()["x-fs-metering"] == (
        '{"method":"POST","path":"/v1/echo","unitsConsumed":{"credits":"7.5"}}'
    )


def test_usage_after_the_response_is_delivered_once(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    state.start()
    assert (
        context.report(CALL, Usage(units_consumed={"credits": "2"})).transport
        == Transport.POST_STREAM
    )
    assert len(platform.reports) == 1
    report = platform.reports[0]
    assert (report.request_id, report.subscription_id) == (context.request_id, "sub_test")
    assert report.usage == {"calls": {"calls": 1}}
    assert report.units_consumed == {"credits": "2"}


def test_one_transport_per_request(platform: Platform, client: Client, clock: Clock) -> None:
    context, state = verified(platform, client, clock)
    context.report(CALL)
    state.start()
    with pytest.raises(ReportError, match="already reported on the response headers"):
        context.report(CALL)
    assert platform.reports == []

    late, late_state = verified(platform, client, clock)
    late_state.start()
    late.report(CALL)
    with pytest.raises(ReportError, match="already delivered"):
        late.report(CALL)
    assert len(platform.reports) == 1


def test_a_delivered_request_never_stamps_headers(
    platform: Platform, client: Client, clock: Clock
) -> None:
    class Reopening(ResponseState):
        open = False

        def is_open(self) -> bool:
            return self.open

    state = Reopening()
    context, _ = verified(platform, client, clock, response=state)
    context.report(CALL)
    state.open = True
    with pytest.raises(ReportError):
        context.report(CALL)
    assert state.start() == {}
    assert len(platform.reports) == 1


def test_without_a_response_usage_is_delivered(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, _ = verified(platform, client, clock, response=None)
    assert context.report(CALL).transport == Transport.POST_STREAM
    assert len(platform.reports) == 1


def test_a_second_dims_set_cannot_join_stamped_usage(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.report(Usage(meter="tokens", values={"n": 1}, dims={"model": "a"}))
    with pytest.raises(ReportError):
        context.report(Usage(meter="tokens", values={"n": 1}, dims={"model": "b"}))
    assert stamped(platform, state)["rawDimsUnits"] == {"tokens": 1}
    assert platform.reports == []


@pytest.mark.parametrize(
    ("usage", "code"),
    [
        (lambda: (), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="Calls", values={"calls": 1}),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="", values={"calls": 1}),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="a" * 65, values={"calls": 1}),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="calls\n", values={"calls": 1}),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="calls", values={}),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="calls"),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="calls", values={"Calls": 1}),), ErrorCode.INVALID_METER_KEY),
        (lambda: (Usage(meter="calls", values={"calls": -1}),), ErrorCode.INVALID_METER_VALUE),
        (lambda: (Usage(meter="calls", values={"calls": 1.5}),), "invalid_meter_value"),  # type: ignore[dict-item]
        (lambda: (Usage(meter="calls", values={"calls": True}),), ErrorCode.INVALID_METER_VALUE),
        (lambda: (Usage(meter="calls", values={"calls": 2**53}),), ErrorCode.INVALID_METER_VALUE),
        (
            lambda: (Usage(meter="calls", values={"calls": 1}, dims={"Model": "a"}),),
            ErrorCode.INVALID_METER_KEY,
        ),
        (
            lambda: (Usage(meter="calls", values={"calls": 1}, dims={"model": ""}),),
            ErrorCode.INVALID_METER_KEY,
        ),
        (
            lambda: (Usage(meter="calls", values={"calls": 1}, dims={"model": "a b"}),),
            ErrorCode.INVALID_METER_KEY,
        ),
        (
            lambda: (Usage(meter="calls", values={"calls": 1}, dims={"model": "é"}),),
            ErrorCode.INVALID_METER_KEY,
        ),
        (
            lambda: (
                Usage(meter="a", values={"n": 1}, dims={"m": "x"}),
                Usage(meter="b", values={"n": 1}, dims={"m": "y"}),
            ),
            ErrorCode.INVALID_METER_VALUE,
        ),
        (lambda: (Usage(units_consumed={}),), ErrorCode.INVALID_UNITS_CONSUMED),
        (
            lambda: (Usage(units_consumed={"credits": "1.2345678901"}),),
            ErrorCode.INVALID_UNITS_CONSUMED,
        ),
        (lambda: (Usage(units_consumed={"credits": "01"}),), ErrorCode.INVALID_UNITS_CONSUMED),
        (lambda: (Usage(units_consumed={"credits": "-1"}),), ErrorCode.INVALID_UNITS_CONSUMED),
        (
            lambda: (Usage(units_consumed={"credits": "1234567890"}),),
            ErrorCode.INVALID_UNITS_CONSUMED,
        ),
        (lambda: (Usage(units_consumed={"credits": 1.5}),), "invalid_units_consumed"),  # type: ignore[dict-item]
        (lambda: (Usage(units_consumed={"__proto__": "1"}),), ErrorCode.INVALID_UNITS_CONSUMED),
        (lambda: (Usage(units_consumed={"bad key": "1"}),), ErrorCode.INVALID_UNITS_CONSUMED),
        (
            lambda: (Usage(units_consumed={f"u{i}": "1" for i in range(17)}),),
            ErrorCode.INVALID_UNITS_CONSUMED,
        ),
        (
            lambda: (Usage(units_consumed={"c": "999999999"}), Usage(units_consumed={"c": "1"})),
            ErrorCode.INVALID_UNITS_CONSUMED,
        ),
        (lambda: ({"meter": "calls"},), ErrorCode.INVALID_METER_KEY),
    ],
)
def test_malformed_usage_is_refused_and_nothing_is_reported(
    platform: Platform,
    client: Client,
    clock: Clock,
    usage: Callable[[], tuple[Usage, ...]],
    code: str,
) -> None:
    context, state = verified(platform, client, clock)
    with pytest.raises(UsageError) as caught:
        context.report(*usage())
    assert caught.value.code == code
    assert state.start() == {}
    assert platform.reports == []


def test_units_are_summed_exactly(platform: Platform, client: Client, clock: Clock) -> None:
    context, state = verified(platform, client, clock)
    context.report(
        Usage(units_consumed={"usd": "0.1", "credits": "3"}),
        Usage(units_consumed={"usd": "0.2"}),
        Usage(units_consumed={"usd": "0.000000001"}),
    )
    assert stamped(platform, state)["unitsConsumed"] == {"credits": "3", "usd": "0.300000001"}


def test_stream_meter_sums_and_reports_once(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    assert context.meter_stream() is meter
    state.start()
    for _ in range(3):
        meter.add(Usage(meter="tokens", values={"output_tokens": 2}))
    meter.add(Usage(units_consumed={"credits": "0.5"}))
    meter.add(Usage(meter="calls", values={"calls": 1}, units_consumed={"credits": "0.5"}))
    assert not meter.ended
    assert meter.end().transport == Transport.POST_STREAM
    assert meter.ended
    assert meter.end().transport == Transport.POST_STREAM
    assert meter.abort().transport == Transport.POST_STREAM
    assert len(platform.reports) == 1
    assert platform.reports[0].usage == {"tokens": {"output_tokens": 6}, "calls": {"calls": 1}}
    assert platform.reports[0].units_consumed == {"credits": "1"}
    with pytest.raises(UsageError, match="after the stream meter ended"):
        meter.add(Usage(meter="tokens", values={"output_tokens": 1}))


def test_stream_meter_ended_before_the_response_rides_the_headers(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    meter.add(Usage(meter="tokens", values={"output_tokens": 4}))
    assert meter.end().transport == Transport.RESPONSE_HEADERS
    assert stamped(platform, state)["rawDimsUnits"] == {"tokens": 4}
    assert platform.reports == []


def test_stream_meter_refuses_malformed_usage_without_losing_its_total(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()
    meter.add(Usage(meter="tokens", values={"output_tokens": 2}, dims={"model": "a"}))
    for bad in (
        Usage(meter="tokens", values={"output_tokens": 1}, dims={"model": "b"}),
        Usage(meter="tokens", values={"output_tokens": 1}),
        Usage(meter="tokens", values={"output_tokens": 2**53 - 2}, dims={"model": "a"}),
    ):
        with pytest.raises(UsageError):
            meter.add(bad)
    with pytest.raises(UsageError):
        meter.add(Usage(meter="Tokens", values={"output_tokens": 1}, dims={"model": "a"}))
    with pytest.raises(UsageError):
        meter.add(
            Usage(
                meter="tokens",
                values={"output_tokens": 1},
                dims={"model": "a"},
                units_consumed={"x": "bad"},
            )
        )
    meter.end()
    assert stamped(platform, state)["measurements"] == [
        {"meter": "tokens", "values": {"output_tokens": 2}, "dims": {"model": "a"}}
    ]


def test_an_empty_stream_meter_reports_nothing(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    assert context.meter_stream().end().transport == Transport.POST_STREAM
    assert state.start() == {}
    assert platform.reports == []


def test_stream_meter_is_safe_to_add_to_from_many_threads(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    meter = context.meter_stream()

    def work() -> None:
        for _ in range(500):
            meter.add(Usage(meter="tokens", values={"output_tokens": 1}))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    meter.end()
    assert stamped(platform, state)["rawDimsUnits"] == {"tokens": 4000}


def test_finish_settles_an_open_meter_on_the_headers(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.meter_stream().add(Usage(meter="tokens", values={"output_tokens": 9}))
    context.finish()
    context.finish()
    assert stamped(platform, state)["rawDimsUnits"] == {"tokens": 9}
    assert platform.reports == []


def test_finish_delivers_in_the_background_once_the_response_started(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.meter_stream().add(Usage(meter="tokens", values={"output_tokens": 5}))
    state.start()
    context.finish()
    context.finish()
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 5}}]
    assert platform.calls[-1] == "/v1/runtime/health"


def test_finish_without_a_meter_reports_nothing(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context.finish()
    assert state.start() == {}
    assert client.close() is True
    assert platform.reports == []


def test_close_reports_whether_deliveries_finished(platform: Platform, clock: Clock) -> None:
    release = threading.Event()
    slow = platform.transport

    def transport(request):
        if request.url.endswith("/_fs/usage/reports"):
            release.wait(5)
        return slow(request)

    client = platform.client(_now=clock, http_client=transport)
    context, state = verified(platform, client, clock)
    context.meter_stream().add(Usage(meter="tokens", values={"output_tokens": 5}))
    state.start()
    context.finish()
    assert client.close(timeout=0.05) is False
    release.set()


def test_post_stream_delivery_needs_a_subscription(
    platform: Platform, client: Client, clock: Clock
) -> None:
    request = platform.request(clock=clock)
    context = client.verify_request(request)
    with pytest.raises(ReportError, match="no subscription"):
        context.report(CALL)
    assert platform.reports == []


def test_post_stream_delivery_respects_the_key_limits(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["metering"] = {"allowedMeters": ["tokens"], "perEventMax": 10}
    context, _ = verified(platform, client, clock, response=None)
    with pytest.raises(ReportError, match="not one this secret key may report"):
        context.report(CALL)
    other, _ = verified(platform, client, clock, response=None)
    with pytest.raises(ReportError, match="per-report maximum"):
        other.report(Usage(meter="tokens", values={"output_tokens": 11}))
    assert platform.reports == []


def test_post_stream_delivery_needs_metering_enabled(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["metering"] = {"enabled": False}
    context, _ = verified(platform, client, clock, response=None)
    with pytest.raises(ReportError, match="not enabled"):
        context.report(CALL)


def test_post_stream_event_shape_and_signature(platform: Platform, clock: Clock) -> None:
    sent: list[Any] = []

    def transport(request):
        if request.url.endswith("/_fs/usage/reports"):
            sent.append(request)
        return platform.transport(request)

    client = platform.client(_now=clock, http_client=transport)
    context, _ = verified(platform, client, clock, response=None)
    context.report(Usage(meter="tokens", values={"b": 2, "a": 1}, dims={"model": "m"}))
    (request,) = sent
    event = json.loads(request.body)
    nonce = event.pop("nonce")
    assert len(nonce) == 36
    assert list(event) == [
        "requestId",
        "subscriptionId",
        "meters",
        "subscriberId",
        "routeId",
        "compiledPlanId",
        "occurredAt",
        "measurementsVersion",
        "measurements",
    ]
    signed = context.signed_context
    assert signed is not None
    assert event == {
        "requestId": context.request_id,
        "subscriptionId": "sub_test",
        "meters": {"tokens": 3},
        # Who, where, on which plan and when, so that the usage appears in analytics.
        "subscriberId": signed.subscriber_id,
        "routeId": context.route_id,
        "compiledPlanId": signed.compiled_plan_id,
        "occurredAt": datetime.fromtimestamp(clock(), tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "measurementsVersion": 1,
        "measurements": [{"meter": "tokens", "values": {"a": 1, "b": 2}, "dims": {"model": "m"}}],
    }
    assert request.headers["x-fs-metering-sig"] == _wire.hmac_base64url(
        request.body, platform.secret_key
    )
    assert request.headers["Authorization"] == f"Bearer {platform.secret_key}"
    assert request.url == "https://api.farthershore.test/_fs/usage/reports"


def test_stream_warning_when_the_route_does_not_declare_post_stream_billing(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["metering"] = {"postStreamRouteIds": ["route_other"]}
    context, _ = verified(platform, client, clock)
    assert "post-stream billing" in (context.meter_stream().warning or "")
    platform.overrides["metering"] = {"postStreamRouteIds": ["route_test"]}
    declared = platform.client(_now=clock)
    context, _ = verified(platform, declared, clock)
    assert context.meter_stream().warning is None


class Flaky:
    def __init__(self, platform: Platform, responses: list[Any]) -> None:
        self.platform = platform
        self.responses = responses
        self.attempts = 0

    def __call__(self, request):
        if not request.url.endswith("/_fs/usage/reports"):
            return self.platform.transport(request)
        self.attempts += 1
        if self.responses:
            answer = self.responses.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return self.platform.transport(request)


def deliver(platform: Platform, clock: Clock, responses: list[Any]) -> tuple[Flaky, list[float]]:
    flaky = Flaky(platform, responses)
    slept: list[float] = []
    client = platform.client(_now=clock, _sleep=slept.append, http_client=flaky)
    context, _ = verified(platform, client, clock, response=None)
    context.report(CALL)
    return flaky, slept


def unavailable(status: int = 503, **headers: str) -> HTTPResponse:
    body = b'{"error":{"code":"unavailable","message":"try later"}}'
    return HTTPResponse(status=status, headers=headers, body=body)


def test_delivery_retries_then_succeeds(platform: Platform, clock: Clock) -> None:
    flaky, slept = deliver(platform, clock, [unavailable(), OSError("reset"), unavailable(429)])
    assert flaky.attempts == 4
    assert slept == [0.1, 0.25, 0.5]
    assert len(platform.reports) == 1


def test_delivery_gives_up_after_three_retries(platform: Platform, clock: Clock) -> None:
    with pytest.raises(ReportError) as caught:
        deliver(platform, clock, [unavailable()] * 4)
    assert (caught.value.platform_status, caught.value.platform_code) == (503, "unavailable")
    assert (caught.value.code, caught.value.status) == (None, None)
    assert caught.value.transport == Transport.POST_STREAM
    assert platform.reports == []
    with pytest.raises(ReportError, match="reset"):
        deliver(platform, clock, [OSError("reset")] * 4)


def test_delivery_does_not_retry_a_refusal(platform: Platform, clock: Clock) -> None:
    flaky = Flaky(platform, [unavailable(400)])
    client = platform.client(_now=clock, _sleep=lambda seconds: None, http_client=flaky)
    context, _ = verified(platform, client, clock, response=None)
    with pytest.raises(ReportError) as caught:
        context.report(CALL)
    assert flaky.attempts == 1
    assert caught.value.platform_status == 400


def test_delivery_honours_retry_after(platform: Platform, clock: Clock) -> None:
    _, slept = deliver(
        platform,
        clock,
        [
            unavailable(**{"retry-after": "2"}),
            unavailable(**{"retry-after": "600"}),
            unavailable(**{"retry-after": "soon"}),
        ],
    )
    assert slept == [2.0, 10.0, 0.5]


def test_a_retry_after_that_is_not_a_number_uses_the_normal_delay(
    platform: Platform, clock: Clock
) -> None:
    _, slept = deliver(
        platform,
        clock,
        [unavailable(**{"retry-after": "NaN"}), unavailable(**{"retry-after": "-1"})],
    )
    assert slept == [0.1, 0.25]


def test_fail_next_reports_in_the_test_kit(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.fail_next_reports(2)
    context, _ = verified(platform, client, clock, response=None)
    context.report(CALL)
    assert platform.count("/_fs/usage/reports") == 3
    assert len(platform.reports) == 1


def test_late_usage_goes_to_the_address_signed_into_the_request(
    platform: Platform, client: Client, clock: Clock
) -> None:
    sent: list[HTTPRequest] = []
    inner = platform.transport

    def transport(request: HTTPRequest) -> HTTPResponse:
        sent.append(request)
        return inner(request)

    client = platform.client(_now=clock, http_client=transport)
    address = "https://pr-12.customers.example:8443/_fs/usage/reports"
    platform.overrides["metering"] = {"endpoint": "/v1/elsewhere"}
    context, state = verified(platform, client, clock, report_url=address)
    assert context.report_url == address
    state.start()
    context.report(CALL)
    assert [request.url for request in sent][-1] == address


def test_late_usage_falls_back_to_the_configured_address(
    platform: Platform, client: Client, clock: Clock
) -> None:
    context, state = verified(platform, client, clock)
    context._report_url = ""
    state.start()
    context.report(CALL)
    assert platform.calls[-1] == "/v1/metering/events"
    assert len(platform.reports) == 1
