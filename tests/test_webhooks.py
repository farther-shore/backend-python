from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

import pytest

from conftest import Clock, Platform
from farthershore_backend import (
    Client,
    ConfigurationError,
    ErrorCode,
    FartherShoreError,
    HTTPResponse,
    SignatureRefusalReason,
    WebhookClaim,
    WebhookClaimState,
    WebhookDelivery,
    WebhookEvent,
    WebhookEventType,
    WebhookRejection,
    WebhookVerificationError,
    WebhookVerificationReason,
    verify_webhook,
)
from farthershore_backend.testing import FakePlatform

OTHER_KEY = "0" * 64


def signed(platform: FakePlatform, body: bytes, clock: Clock, **changes: Any) -> dict[str, str]:
    """Sign any body, stating what the body states or what ``changes`` say."""
    envelope: dict[str, Any] = {}
    with contextlib.suppress(ValueError):
        envelope = json.loads(body)
    return platform._sign_delivery(
        body,
        **{
            "delivery_id": "msg_1",
            "event_type": str(envelope.get("type")),
            "business_id": str(envelope.get("businessId")),
            "environment_id": envelope.get("environmentId") or "",
            "timestamp": int(clock.now),
            **changes,
        },
    )


BODY = b'{"businessId":"biz_test","environmentId":null,"type":"webhook.test"}'


def reason(
    platform: FakePlatform, clock: Clock, headers: dict[str, str], body: bytes = BODY
) -> tuple[str, str | None]:
    with pytest.raises(WebhookVerificationError) as caught:
        verify_webhook(
            body,
            headers,
            platform.secret_key,
            now=clock.now,
            trusted_roots=platform.trusted_roots,
        )
    return caught.value.reason.value, caught.value.detail


def test_verify_returns_the_delivery(platform: Platform, clock: Clock) -> None:
    headers = signed(platform, BODY, clock)

    def verify(body: Any, given: dict[str, str], now: float) -> WebhookDelivery:
        return verify_webhook(
            body, given, platform.secret_key, now=now, trusted_roots=platform.trusted_roots
        )

    delivery = verify(BODY, headers, clock.now)
    assert (delivery.id, delivery.business_id, delivery.environment_id, delivery.type) == (
        "msg_1",
        "biz_test",
        None,
        "webhook.test",
    )
    assert delivery.signed_at.timestamp() == clock.now
    assert verify(BODY.decode(), headers, clock.now + 65) == delivery
    upper = {name.upper(): value for name, value in headers.items()}
    assert verify(bytearray(BODY), upper, clock.now) == delivery
    preview = BODY.replace(b"null", b'"env_1"')
    assert verify(preview, signed(platform, preview, clock), clock.now).environment_id == "env_1"


def test_verify_trusts_only_the_pinned_roots_unless_told(platform: Platform, clock: Clock) -> None:
    with pytest.raises(WebhookVerificationError) as caught:
        verify_webhook(BODY, signed(platform, BODY, clock), platform.secret_key, now=clock.now)
    assert caught.value.detail == SignatureRefusalReason.UNKNOWN_PLATFORM_ROOT


@pytest.mark.parametrize("secret_key", ["", "sk_live_x", None, ["fsrt_test_x"]])
def test_verify_needs_a_backend_secret_key(secret_key: Any) -> None:
    with pytest.raises(ConfigurationError):
        verify_webhook(BODY, {}, secret_key)


def test_verify_refusals(platform: Platform, clock: Clock) -> None:
    headers = signed(platform, BODY, clock)
    for name in headers:
        without = {key: value for key, value in headers.items() if key != name}
        assert reason(platform, clock, without) == ("missing_headers", None)
        assert reason(platform, clock, {**headers, name: ""}) == ("missing_headers", None)

    def changed(**changes: str) -> tuple[str, str | None]:
        named = {"x-fs-" + key.replace("_", "-"): value for key, value in changes.items()}
        return reason(platform, clock, {**headers, **named})

    for timestamp in ("soon", "1" * 13, "+5", " 5", "05", "5\n", "1_0", "٣", "-1"):
        assert changed(webhook_timestamp=timestamp) == ("invalid_timestamp", None)
    for key_ids in ("junk", "A" * 64, f"{'1' * 64},{'0' * 64}", platform.key_id + "\n"):
        assert changed(key_ids=key_ids) == ("missing_headers", "key_ids")
    bad = ("no_matching_signature", "bad_signature")
    assert changed(webhook_id="msg_2") == bad
    assert changed(webhook_id="msg\n1") == bad
    assert changed(webhook_signature="v1,abc") == bad
    assert changed(webhook_timestamp=str(int(clock.now) + 1)) == bad
    assert changed(key_ids=",".join(sorted((platform.key_id, OTHER_KEY)))) == bad
    assert changed(certificate="junk") == ("no_matching_signature", "certificate_invalid")
    request = platform.request(clock=clock).headers["x-fs-certificate"]
    assert changed(certificate=request) == ("no_matching_signature", "certificate_invalid")
    old = signed(platform, BODY, clock, timestamp=int(clock.now) - 7 * 86_400)["x-fs-certificate"]
    assert changed(certificate=old) == ("no_matching_signature", "certificate_expired")


def test_verify_covers_the_body(platform: Platform, clock: Clock) -> None:
    headers = signed(platform, BODY, clock)
    bad = ("no_matching_signature", "bad_signature")
    for name in (b"biz_test", b"webhook.test"):
        assert reason(platform, clock, headers, BODY.replace(name, b"other")) == bad
    assert reason(platform, clock, headers, BODY.replace(b"null", b'"env_1"')) == bad
    # A body that states the same facts but is not the same body.
    for body in (BODY + b" ", BODY.replace(b"{", b'{"id":"x",', 1)):
        assert reason(platform, clock, headers, body) == bad


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{nope",
        b"[]",
        b"null",
        b"\xff\xfe",
        b"[" * 100_000,
        b'{"environmentId":null,"type":"t"}',
        b'{"businessId":7,"environmentId":null,"type":"t"}',
        b'{"businessId":"b","environmentId":7,"type":"t"}',
        b'{"businessId":"b","environmentId":null,"type":null}',
    ],
    ids=lambda body: repr(body[:30]),
)
def test_a_body_that_is_not_an_event_is_not_authentic(
    platform: Platform, clock: Clock, body: bytes
) -> None:
    headers = signed(platform, BODY, clock)
    assert reason(platform, clock, headers, body) == ("no_matching_signature", "malformed_body")


def test_a_delivery_for_another_secret_key_is_refused(platform: Platform, clock: Clock) -> None:
    headers = signed(platform, BODY, clock, key_ids=[OTHER_KEY])
    assert reason(platform, clock, headers) == ("no_matching_signature", "key_not_authorized")
    both = signed(platform, BODY, clock, key_ids=[OTHER_KEY, platform.key_id])
    verify_webhook(
        BODY, both, platform.secret_key, now=clock.now, trusted_roots=platform.trusted_roots
    )


def test_timestamp_tolerance_covers_past_and_future(platform: Platform, clock: Clock) -> None:
    certificate = signed(platform, BODY, clock)["x-fs-certificate"]
    for offset, code in ((-66, True), (-65, False), (5, False), (6, True)):
        headers = signed(platform, BODY, clock, timestamp=int(clock.now) + offset)
        headers["x-fs-certificate"] = certificate
        if code:
            assert reason(platform, clock, headers) == (
                "timestamp_out_of_tolerance",
                "expired_signature",
            )
        else:
            verify_webhook(
                BODY,
                headers,
                platform.secret_key,
                now=clock.now,
                trusted_roots=platform.trusted_roots,
            )


def deliver(client: Client, delivery: Any, **changes: Any) -> tuple[int, dict[str, Any]]:
    response = client.handle_webhook(
        changes.get("method", "POST"),
        changes.get("headers", delivery.headers),
        changes.get("body", delivery.body),
    )
    return response.status, dict(response.body)


def test_a_delivery_reaches_its_handler(platform: Platform) -> None:
    client = platform.client()
    received: list[WebhookEvent] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(received.append)
    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED, {"subscriptionId": "sub_1"}
    )
    assert deliver(client, delivery) == (200, {"ok": True, "kind": "handled", "id": delivery.id})
    (event,) = received
    assert (event.id, event.type) == (delivery.id, WebhookEventType.SUBSCRIPTION_CREATED)
    assert event.data == {"subscriptionId": "sub_1"}
    assert event.business_id == "biz_test"
    assert event.environment.is_production
    assert event.signed_at.timestamp() > 0
    deliver(client, platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}))
    # Nothing but the configuration is ever read, and only once.
    assert platform.calls == ["/v1/runtime/bootstrap"]


def test_only_post_is_accepted(platform: Platform) -> None:
    response = platform.client().handle_webhook("GET", {}, b"")
    assert (response.status, response.body, response.headers) == (
        405,
        {"error": ErrorCode.METHOD_NOT_ALLOWED},
        {"Allow": "POST"},
    )
    assert platform.calls == []


def test_unhandled_and_unknown_events_are_acknowledged(platform: Platform) -> None:
    client = platform.client()
    unknown: list[WebhookEvent] = []
    delivery = platform.sign_webhook(WebhookEventType.PAYMENT_FAILED, {"subscriptionId": "sub_1"})
    assert deliver(client, delivery)[1]["kind"] == "ignored"
    newer = platform.sign_webhook("invoice.finalized", {"anything": [1, 2]})
    assert deliver(client, newer) == (200, {"ok": True, "kind": "unknown_type", "id": newer.id})

    @client.on_unknown
    def observe(event: WebhookEvent) -> None:
        unknown.append(event)
        raise RuntimeError("observer failed")

    newer = platform.sign_webhook("invoice.finalized", {"anything": [1, 2]})
    assert deliver(client, newer)[0] == 200
    assert [event.type for event in unknown] == ["invoice.finalized"]


def test_a_failing_handler_asks_for_a_retry(platform: Platform) -> None:
    client = platform.client()

    @client.on(WebhookEventType.PAYMENT_FAILED)
    def explode(event: WebhookEvent) -> None:
        raise RuntimeError("database is down")

    delivery = platform.sign_webhook(WebhookEventType.PAYMENT_FAILED, {})
    assert deliver(client, delivery) == (500, {"error": ErrorCode.HANDLER_ERROR, "id": delivery.id})


def test_a_coroutine_handler_runs_from_sync_code(platform: Platform) -> None:
    client = platform.client()
    received: list[str] = []

    @client.on(WebhookEventType.WEBHOOK_TEST)
    async def handle(event: WebhookEvent) -> None:
        received.append(event.id)

    delivery = platform.sign_webhook(
        WebhookEventType.WEBHOOK_TEST, {"businessId": "biz_test", "sentAt": "now"}
    )
    assert deliver(client, delivery)[0] == 200
    assert received == [delivery.id]


def test_unauthentic_deliveries_never_reach_a_handler(platform: Platform) -> None:
    client = platform.client()
    received: list[WebhookEvent] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(received.append)
    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED, {"subscriptionId": "sub_1"}
    )
    tampered = delivery.body.replace(b"sub_1", b"sub_2")
    assert deliver(client, delivery, body=tampered) == (401, {"error": "no_matching_signature"})
    stale = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, at=time.time() - 300)
    assert deliver(client, stale) == (401, {"error": "timestamp_out_of_tolerance"})
    assert deliver(client, delivery, headers={}) == (400, {"error": "missing_headers"})
    other = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, key_ids=[OTHER_KEY])
    assert deliver(client, other) == (401, {"error": "no_matching_signature"})
    forged = Platform().sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    assert deliver(client, forged) == (401, {"error": "no_matching_signature"})
    assert deliver(client, delivery, body=b"x" * (1024 * 1024 + 1)) == (
        413,
        {"error": ErrorCode.PAYLOAD_TOO_LARGE},
    )
    assert received == []


def resign(platform: Platform, delivery: Any, change: Any) -> Any:
    envelope = json.loads(delivery.body)
    change(envelope)
    body = json.dumps(envelope).encode()
    clock = Clock(float(delivery.headers["x-fs-webhook-timestamp"]))
    headers = signed(platform, body, clock, delivery_id=delivery.id)
    return type(delivery)(id=delivery.id, body=body, headers=headers)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda e: e.update(id="other"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.pop("type"), (401, WebhookVerificationReason.NO_MATCHING_SIGNATURE)),
        (lambda e: e.update(createdAt="yesterday"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.update(data=[]), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e["data"].update(subscriptionId=7), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.pop("environmentId"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.update(environmentId="env_1"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.pop("environment"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e["environment"].update(extra=1), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e["environment"].update(kind="preview"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e["environment"].update(kind=["production"]), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e["environment"].update(kind={}), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.update(businessId="biz_other"), (401, ErrorCode.BUSINESS_MISMATCH)),
        (
            lambda e: (
                e.update(environmentId="env_9"),
                e["environment"].update(id="env_9", kind="preview", slug="production"),
            ),
            (401, ErrorCode.ENVIRONMENT_MISMATCH),
        ),
    ],
)
def test_a_signed_but_malformed_or_foreign_envelope_is_refused(
    platform: Platform, change: Any, expected: tuple[int, str]
) -> None:
    client = platform.client()
    received: list[WebhookEvent] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(received.append)
    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED, {"subscriptionId": "sub_1"}
    )
    status, body = deliver(client, resign(platform, delivery, change))
    assert (status, body["error"]) == expected
    assert received == []


def test_an_event_for_an_environment_the_key_does_not_serve_is_refused(
    platform: Platform,
) -> None:
    platform.overrides["environment"] = {
        "scope": "non-production",
        "accepts": {"production": False, "nonProduction": "all"},
    }
    client = platform.client()
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    assert deliver(client, delivery) == (401, {"error": ErrorCode.ENVIRONMENT_MISMATCH})


def test_client_errors_are_typed() -> None:
    error = FartherShoreError(ErrorCode.ROUTE_UNKNOWN, "no", details={"routeId": "r"})
    assert error.to_response() == (403, {"routeId": "r", "error": ErrorCode.ROUTE_UNKNOWN})
    assert str(error) == "route_unknown: no"


def test_a_configuration_that_cannot_be_read_asks_for_a_retry(
    platform: Platform, clock: Clock
) -> None:
    clock.now = time.time()
    client = platform.client(_now=clock)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    platform.fail["/v1/runtime/bootstrap"] = HTTPResponse(status=503)
    for _ in range(5):
        assert deliver(client, delivery) == (401, {"error": ErrorCode.JWKS_UNAVAILABLE})
    assert platform.count("/v1/runtime/bootstrap") == 1
    clock.advance(5.1)
    del platform.fail["/v1/runtime/bootstrap"]
    assert deliver(client, delivery)[0] == 200


def test_a_delivery_that_cannot_be_authentic_costs_no_platform_call(platform: Platform) -> None:
    client = platform.client()
    stale = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, at=time.time() - 3600)
    assert deliver(client, stale) == (401, {"error": "timestamp_out_of_tolerance"})
    assert deliver(client, stale, headers={}) == (400, {"error": "missing_headers"})
    assert platform.calls == []


def test_an_async_handler_runs_when_the_blocking_entry_is_called_inside_a_loop(
    platform: Platform,
) -> None:
    client = platform.client()
    received: list[str] = []

    @client.on(WebhookEventType.SUBSCRIPTION_CREATED)
    async def handler(event: WebhookEvent[Any]) -> None:
        await asyncio.sleep(0)
        received.append(event.id)

    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})

    async def main() -> int:
        return deliver(client, delivery)[0]

    assert asyncio.run(main()) == 200
    assert len(received) == 1


def test_an_unknown_event_observer_that_returns_a_failing_coroutine_is_still_acknowledged(
    platform: Platform,
) -> None:
    client = platform.client()

    async def failing(event: WebhookEvent[Any]) -> None:
        raise RuntimeError("boom")

    client.on_unknown(lambda event: failing(event))
    delivery = platform.sign_webhook("something.new", {})
    assert deliver(client, delivery)[0] == 200
    response = asyncio.run(client.handle_webhook_async("POST", delivery.headers, delivery.body))
    assert response.status == 200


def test_a_delivery_id_that_is_not_text_is_refused_not_raised(platform: Platform) -> None:
    client = platform.client()
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    headers = {**delivery.headers, "x-fs-webhook-id": "msg_\udcff"}
    assert deliver(client, delivery, headers=headers) == (401, {"error": "no_matching_signature"})


def test_a_number_too_large_for_a_float_does_not_raise() -> None:
    from farthershore_backend._webhook_events import _field_ok

    assert _field_ok("number", 10**400) is True
    assert _field_ok("number|null", 10**400) is True
    assert _field_ok("number", True) is False
    assert _field_ok("number", float("inf")) is False


REFUSED_BEFORE_A_HANDLER: list[tuple[Any, str, str | None]] = [
    (lambda d: {"headers": {}}, "missing_headers", None),
    (lambda d: {"body": b"{}"}, "no_matching_signature", "malformed_body"),
    (lambda d: {"body": d.body + b" "}, "no_matching_signature", "bad_signature"),
    (lambda d: {"body": None}, "payload_too_large", "the body exceeds the 1048576-byte limit"),
]


@pytest.mark.parametrize("sync", [True, False])
@pytest.mark.parametrize(("change", "code", "detail"), REFUSED_BEFORE_A_HANDLER)
def test_an_observer_sees_why_a_delivery_was_refused(
    platform: Platform, sync: bool, change: Any, code: str, detail: str | None
) -> None:
    client = platform.client()
    seen: list[WebhookRejection] = []
    client.on_rejected(seen.append)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    given = {"headers": delivery.headers, "body": delivery.body, **change(delivery)}
    if sync:
        answer = client.handle_webhook("POST", given["headers"], given["body"])
    else:
        answer = asyncio.run(client.handle_webhook_async("POST", given["headers"], given["body"]))
    assert answer.body == {"error": code}
    assert seen == [WebhookRejection(seen[0].reason, detail)]
    assert seen[0].reason == code


def test_an_observer_sees_a_genuine_delivery_this_client_does_not_serve(
    platform: Platform,
) -> None:
    staging = platform.preview("staging")
    client = platform.client(environment="production")
    seen: list[WebhookRejection] = []

    @client.on_rejected
    async def observe(rejection: WebhookRejection) -> None:
        seen.append(rejection)

    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, environment=staging)
    assert deliver(client, delivery)[0] == 401
    assert [rejection.reason for rejection in seen] == [ErrorCode.ENVIRONMENT_MISMATCH]
    deliver(client, platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}))
    assert len(seen) == 1


class Processed:
    """A store that has seen everything."""

    def claim(self, delivery_id: str) -> WebhookClaim:
        return WebhookClaim(WebhookClaimState.PROCESSED)

    def settle(self, delivery_id: str, token: str, processed: bool) -> None:
        raise AssertionError("a repeat has no lease to settle")


def test_an_observer_sees_a_repeat(platform: Platform) -> None:
    client = platform.client(webhook_store=Processed())
    handled: list[WebhookEvent] = []
    seen: list[WebhookEvent] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(handled.append)
    client.on_duplicate(seen.append)
    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED, {"subscriptionId": "sub_1"}
    )
    expected = {"ok": True, "kind": "duplicate", "id": delivery.id}
    assert deliver(client, delivery) == (200, expected)
    response = asyncio.run(client.handle_webhook_async("POST", delivery.headers, delivery.body))
    assert response.body == expected
    assert [(event.id, event.data["subscriptionId"]) for event in seen] == [
        (delivery.id, "sub_1")
    ] * 2
    assert handled == []


def _raises(seen: Any) -> None:
    raise RuntimeError("observer failed")


async def _raises_later(seen: Any) -> None:
    raise RuntimeError("observer failed")


@pytest.mark.parametrize("observer", [_raises, _raises_later])
def test_an_observer_that_fails_never_changes_the_answer(platform: Platform, observer: Any) -> None:
    client = platform.client(webhook_store=Processed())
    for register in (client.on_unknown, client.on_rejected, client.on_duplicate):
        assert register(observer) is observer
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})

    async def both(headers: dict[str, str]) -> list[int]:
        answers = [client.handle_webhook("POST", headers, delivery.body)]
        answers.append(await client.handle_webhook_async("POST", headers, delivery.body))
        return [answer.status for answer in answers]

    assert asyncio.run(both(delivery.headers)) == [200, 200]
    assert asyncio.run(both({})) == [400, 400]
    fresh = platform.client()
    fresh.on_unknown(observer)
    newer = platform.sign_webhook("something.new", {})
    assert deliver(fresh, newer)[0] == 200


class Broken:
    """A webhook store with one method that fails."""

    def __init__(self, method: str) -> None:
        self.method = method

    def claim(self, delivery_id: str) -> WebhookClaim:
        if self.method == "claim":
            raise RuntimeError("it broke")
        if self.method == "processed":
            return WebhookClaim(WebhookClaimState.PROCESSED)
        return WebhookClaim(WebhookClaimState.FRESH, "lease")

    def settle(self, delivery_id: str, token: str, processed: bool) -> None:
        if self.method == "settle":
            raise RuntimeError("it broke")


@pytest.mark.parametrize("entry", ["sync", "async"])
@pytest.mark.parametrize("failing", ["handler", "claim", "settle", "on_unknown", "on_duplicate"])
def test_every_failure_of_the_builders_code_leaves_a_trace(
    platform: Platform, caplog: pytest.LogCaptureFixture, failing: str, entry: str
) -> None:
    caplog.set_level(logging.DEBUG, logger="farthershore_backend")
    store = Broken({"on_duplicate": "processed"}.get(failing, failing))
    client = platform.client(webhook_store=store)
    event_type = "payment.failed"
    if failing == "on_unknown":
        event_type = "something.new"

    def explode(event: Any) -> None:
        raise RuntimeError("it broke")

    if failing == "handler":
        client.on(WebhookEventType.PAYMENT_FAILED)(explode)
    client.on_unknown(explode)
    client.on_duplicate(explode)
    delivery = platform.sign_webhook(event_type, {"subscriptionId": "sub_private"})
    if entry == "sync":
        client.handle_webhook("POST", delivery.headers, delivery.body)
    else:
        asyncio.run(client.handle_webhook_async("POST", delivery.headers, delivery.body))
    (record,) = caplog.records
    assert delivery.id in record.getMessage()
    assert event_type in record.getMessage()
    assert "it broke" in caplog.text
    for secret in (
        platform.secret_key,
        "sub_private",
        delivery.headers["x-fs-webhook-signature"],
    ):
        assert secret not in caplog.text


def test_a_failed_rejection_observer_is_logged_with_the_reason(
    platform: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="farthershore_backend")
    client = platform.client()
    client.on_rejected(_raises)
    client.handle_webhook("POST", {}, b"private body")
    (record,) = caplog.records
    assert "missing_headers" in record.getMessage()
    assert "observer failed" in caplog.text
    assert "private body" not in caplog.text
