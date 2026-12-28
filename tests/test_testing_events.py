"""FakePlatform lists what a backend tracked, for a builder's own tests."""

from __future__ import annotations

import json
from typing import Any

import pytest

from farthershore_backend import HTTPRequest, IncomingRequest, Usage, _wire
from farthershore_backend._product_events import derive_product_event_id
from farthershore_backend.adapter import ResponseState
from farthershore_backend.testing import FakePlatform, TrackedEvent, member

CALLER = member("org_1", "mem_1", "boxes:write")
EVENT = {"id": "2H908GXJ3T331Y5W9DT1XFC616", "name": "export.finished"}


def test_lists_what_the_app_tracked_with_and_without_a_request() -> None:
    platform = FakePlatform()
    with platform.client() as fs:
        state = ResponseState()
        ctx = fs.verify_request(
            IncomingRequest(
                method="POST",
                path="/v1/boxes",
                headers=platform.sign("POST", "/v1/boxes", caller=CALLER),
                response=state,
            )
        )
        ctx.track("box.created", {"size": "small"}, at=1767225600000)
        ctx.report(Usage(meter="boxes", values={"created": 1}))
        # The usage is on the response. The event is not: it went to the platform.
        assert platform.header_usage(state.start()) == {"boxes": {"created": 1}}
        assert ctx.signed_context is not None
        fs.track(
            subscriber_id=ctx.signed_context.subscriber_id,
            report_url=ctx.report_url,
            name="box.expired",
            properties={"hours": 24},
            dedupe_key="box-1",
        )
        assert fs.flush(5)
        created, expired = sorted(platform.tracked, key=lambda event: event.name)
        assert created == TrackedEvent(
            name="box.created",
            properties={"size": "small"},
            id=created.id,
            at=1767225600000,
            subscriber_id="org_1",
            request_id=ctx.request_id,
        )
        assert expired == TrackedEvent(
            name="box.expired",
            properties={"hours": 24},
            # A dedupe key is the customer's own.
            id=derive_product_event_id("box.expired", "org_1\nbox-1"),
            subscriber_id="org_1",
        )
        assert platform.reports == []


def test_closing_the_client_waits_for_the_events_a_request_tracked() -> None:
    platform = FakePlatform()
    fs = platform.client()
    ctx = fs.verify_request(
        IncomingRequest(
            method="POST",
            path="/v1/boxes",
            headers=platform.sign("POST", "/v1/boxes", caller=CALLER),
        )
    )
    ctx.track("box.created")
    assert fs.close(5)
    assert [event.name for event in platform.tracked] == ["box.created"]


def test_an_event_tracked_again_with_the_same_dedupe_key_is_listed_once() -> None:
    platform = FakePlatform()
    with platform.client() as fs:
        job = {"report_url": platform.report_url, "name": "export.finished", "dedupe_key": "job-1"}
        fs.track(subscriber_id="org_1", **job)
        fs.track(subscriber_id="org_1", **job)
        assert [event.subscriber_id for event in platform.tracked] == ["org_1"]
        # The key is each customer's own, and no key is a new event every time.
        fs.track(subscriber_id="org_2", **job)
        fs.track(subscriber_id="org_1", **{**job, "dedupe_key": None})
        fs.track(subscriber_id="org_1", **{**job, "dedupe_key": ""})
        assert [event.subscriber_id for event in platform.tracked] == [
            "org_1",
            "org_2",
            "org_1",
            "org_1",
        ]
        assert len({event.id for event in platform.tracked}) == 4


def test_the_platform_lists_a_report_sent_again_once() -> None:
    platform = FakePlatform()
    report = {"eventsVersion": 1, "subscriberId": "sub_1", "events": [EVENT]}
    assert post(platform, report)[0] == 202
    # A retry is accepted like the first try, and counts once.
    assert post(platform, {**report, "requestId": "req_1"}) == (202, {"accepted": True})
    assert platform.tracked == [
        TrackedEvent(name=EVENT["name"], id=EVENT["id"], subscriber_id="sub_1")
    ]


def post(platform: FakePlatform, body: Any, signature: str | None = None) -> tuple[int, Any]:
    raw = json.dumps(body, separators=(",", ":")).encode()
    if signature is None:
        signature = _wire.hmac_base64url(raw, platform.secret_key)
    response = platform.transport(
        HTTPRequest(
            method="POST",
            url=platform.report_url,
            headers={
                "Authorization": f"Bearer {platform.secret_key}",
                "x-fs-metering-sig": signature,
            },
            body=raw,
        )
    )
    return response.status, json.loads(response.body)


def test_the_platform_takes_a_signed_report_of_events() -> None:
    platform = FakePlatform()
    report = {"eventsVersion": 1, "subscriberId": "sub_1", "requestId": "r", "events": [EVENT]}
    assert post(platform, report) == (202, {"accepted": True})
    assert platform.tracked == [
        TrackedEvent(name=EVENT["name"], id=EVENT["id"], subscriber_id="sub_1", request_id="r")
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"subscriberId": " "},
        {"subscriberId": None},
        {"requestId": ""},
        # An events report names no route, and no key the platform does not know.
        {"routeId": "route_test"},
        {"events": []},
        {"events": [EVENT] * 21},
        {"events": [{"name": "export.finished"}]},
        {"eventsVersion": 2},
        {"customer": "sub_1"},
    ],
)
def test_the_platform_refuses_a_malformed_report_of_events(change: dict[str, Any]) -> None:
    platform = FakePlatform()
    report = {"eventsVersion": 1, "subscriberId": "sub_1", "events": [EVENT], **change}
    status, body = post(platform, report)
    assert (status, body["error"]["code"]) == (422, "report_invalid")
    assert platform.tracked == []


def test_the_platform_refuses_events_whose_signature_does_not_match() -> None:
    platform = FakePlatform()
    report = {"eventsVersion": 1, "subscriberId": "sub_1", "events": [EVENT]}
    status, _ = post(platform, report, signature="forged")
    assert status == 422
    assert platform.tracked == []


def test_failing_the_next_reports_fails_events_too() -> None:
    platform = FakePlatform()
    platform.fail_next_reports(1)
    report = {"eventsVersion": 1, "subscriberId": "sub_1", "events": [EVENT]}
    assert post(platform, report)[0] == 503
    assert post(platform, report)[0] == 202
