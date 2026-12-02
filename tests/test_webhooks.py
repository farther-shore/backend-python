from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import pytest

from conftest import Clock, Platform
from farthershore_backend import (
    Client,
    ErrorCode,
    FartherShoreError,
    HTTPResponse,
    WebhookEvent,
    WebhookEventType,
    WebhookVerificationError,
    verify_webhook,
)
from farthershore_backend._webhook_signing import secret_key_bytes, sign_webhook

SECRET = "fswh_" + base64.b64encode(b"k" * 32).decode()
NOW = 1_800_000_000


def signed(body: bytes = b'{"a":1}', **changes: Any) -> dict[str, str]:
    options = {"secrets": [SECRET], "delivery_id": "msg_1", "timestamp": NOW, "body": body}
    return sign_webhook(**{**options, **changes})


def reason(body: bytes, headers: dict[str, str], secrets: list[str], **options: Any) -> str:
    with pytest.raises(WebhookVerificationError) as caught:
        verify_webhook(body, headers, secrets, now=NOW, **options)
    return caught.value.reason


def test_signature_matches_the_standard_webhooks_reference_vector() -> None:
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    headers = sign_webhook(
        secrets=[secret],
        delivery_id="msg_p5jXN8AQM9LWM0D4loKWxJek",
        timestamp=1614265330,
        body=b'{"test": 2432232314}',
    )
    assert headers["webhook-signature"] == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_verify_returns_the_delivery() -> None:
    delivery = verify_webhook(b'{"a":1}', signed(), [SECRET], now=NOW)
    assert delivery.id == "msg_1"
    assert delivery.signed_at.timestamp() == NOW
    assert verify_webhook('{"a":1}', signed(), [SECRET], now=NOW + 300).id == "msg_1"
    upper = {name.upper(): value for name, value in signed().items()}
    assert verify_webhook(b'{"a":1}', upper, [SECRET], now=NOW).id == "msg_1"


def test_verify_refusals() -> None:
    body, headers = b'{"a":1}', signed()
    for name in headers:
        without = {key: value for key, value in headers.items() if key != name}
        assert reason(body, without, [SECRET]) == "missing_headers"
    assert reason(body, {**headers, "webhook-timestamp": "soon"}, [SECRET]) == "invalid_timestamp"
    assert reason(body, {**headers, "webhook-timestamp": "1" * 13}, [SECRET]) == "invalid_timestamp"
    assert reason(b'{"a":2}', headers, [SECRET]) == "no_matching_signature"
    assert reason(body, {**headers, "webhook-id": "msg_2"}, [SECRET]) == "no_matching_signature"
    assert reason(body, headers, ["fswh_" + base64.b64encode(b"x" * 32).decode()]) == (
        "no_matching_signature"
    )
    assert reason(body, headers, []) == "no_matching_signature"
    assert reason(body, {**headers, "webhook-signature": "v2,abc"}, [SECRET]) == (
        "no_matching_signature"
    )


def test_timestamp_tolerance_covers_past_and_future() -> None:
    body = b'{"a":1}'
    for offset in (-301, 301):
        headers = signed(timestamp=NOW + offset)
        assert reason(body, headers, [SECRET]) == "timestamp_out_of_tolerance"
    verify_webhook(body, signed(timestamp=NOW - 300), [SECRET], now=NOW)
    assert reason(body, signed(timestamp=NOW - 20), [SECRET], tolerance_seconds=10) == (
        "timestamp_out_of_tolerance"
    )


def test_either_secret_verifies_during_a_rotation() -> None:
    previous = "fswh_" + base64.b64encode(b"p" * 32).decode()
    body = b'{"a":1}'
    dual = signed(secrets=[SECRET, previous])
    assert dual["webhook-signature"].count("v1,") == 2
    verify_webhook(body, dual, [SECRET], now=NOW)
    verify_webhook(body, dual, [previous], now=NOW)
    verify_webhook(body, signed(secrets=[previous]), [SECRET, previous], now=NOW)


def test_an_empty_secret_never_signs_or_verifies() -> None:
    for empty in ("", "fswh_", "whsec_", "fswh_!!!"):
        with pytest.raises(ValueError):
            secret_key_bytes(empty)
    forged = sign_webhook(secrets=["x"], delivery_id="msg_1", timestamp=NOW, body=b"{}")
    assert reason(b"{}", forged, ["", "fswh_"]) == "no_matching_signature"
    assert secret_key_bytes("plain") == b"plain"


def test_explicit_secrets_are_checked_when_the_client_is_created(platform: Platform) -> None:
    with pytest.raises(ValueError):
        platform.client(webhook_secrets=[""])
    with pytest.raises(ValueError):
        platform.client(webhook_secrets=[])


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
    assert platform.count("/v1/runtime/webhook-secrets") == 1
    deliver(client, platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}))
    assert platform.count("/v1/runtime/webhook-secrets") == 1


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
    stale = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, at=1_000_000_000)
    assert deliver(client, stale) == (401, {"error": "timestamp_out_of_tolerance"})
    assert deliver(client, delivery, headers={}) == (400, {"error": "missing_headers"})
    other = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, secret=SECRET)
    assert deliver(client, other) == (401, {"error": "no_matching_signature"})
    assert deliver(client, delivery, body=b"x" * (1024 * 1024 + 1)) == (
        413,
        {"error": ErrorCode.PAYLOAD_TOO_LARGE},
    )
    assert received == []


def resign(platform: Platform, delivery: Any, change: Any) -> Any:
    envelope = json.loads(delivery.body)
    change(envelope)
    body = json.dumps(envelope).encode()
    headers = sign_webhook(
        secrets=[platform.webhook_secret],
        delivery_id=delivery.id,
        timestamp=int(delivery.headers["webhook-timestamp"]),
        body=body,
    )
    return type(delivery)(id=delivery.id, body=body, headers=headers)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda e: e.update(id="other"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.pop("type"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.update(createdAt="yesterday"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.update(data=[]), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e["data"].update(subscriptionId=7), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.pop("environmentId"), (400, ErrorCode.INVALID_ENVELOPE)),
        (lambda e: e.update(environmentId=7), (400, ErrorCode.INVALID_ENVELOPE)),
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


def test_a_body_that_is_not_json_is_refused(platform: Platform) -> None:
    client = platform.client()
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    headers = sign_webhook(
        secrets=[platform.webhook_secret],
        delivery_id=delivery.id,
        timestamp=int(delivery.headers["webhook-timestamp"]),
        body=b"{nope",
    )
    assert deliver(client, delivery, headers=headers, body=b"{nope") == (
        400,
        {"error": ErrorCode.INVALID_JSON},
    )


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


def test_a_secret_scoped_to_other_environments_does_not_authorize(platform: Platform) -> None:
    platform.secrets_body = {
        "secrets": [
            {"secret": platform.webhook_secret, "scope": "env:env_1", "environmentIds": ["env_1"]}
        ]
    }
    client = platform.client()
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    assert deliver(client, delivery) == (401, {"error": ErrorCode.ENVIRONMENT_MISMATCH})


def test_a_rotated_secret_is_picked_up_at_most_every_ten_seconds(
    platform: Platform, clock: Clock
) -> None:
    client = platform.client(_now=clock)
    rotated = "fswh_" + base64.b64encode(b"r" * 32).decode()

    def send(secret: str) -> int:
        delivery = platform.sign_webhook(
            WebhookEventType.SUBSCRIPTION_CREATED, {}, secret=secret, at=clock.now
        )
        return deliver(client, delivery)[0]

    assert send(platform.webhook_secret) == 200
    assert send(rotated) == 401
    assert platform.count("/v1/runtime/webhook-secrets") == 2
    assert send(rotated) == 401
    assert platform.count("/v1/runtime/webhook-secrets") == 2
    previous, platform.webhook_secret = platform.webhook_secret, rotated
    clock.advance(11)
    assert send(rotated) == 200
    assert platform.count("/v1/runtime/webhook-secrets") == 3
    assert send(previous) == 401


def test_a_previous_secret_verifies_until_it_expires(platform: Platform, clock: Clock) -> None:
    previous = "fswh_" + base64.b64encode(b"p" * 32).decode()
    platform.secrets_body = {
        "secrets": [
            {
                "secret": platform.webhook_secret,
                "scope": "all",
                "environmentIds": [None],
                "previousSecret": previous,
                "previousSecretExpiresAt": "2027-01-15T08:01:40.000Z",
            }
        ],
        "refreshAfterSeconds": 60,
    }
    client = platform.client(_now=clock)

    def send() -> int:
        delivery = platform.sign_webhook(
            WebhookEventType.SUBSCRIPTION_CREATED, {}, secret=previous, at=clock.now
        )
        return deliver(client, delivery)[0]

    assert send() == 200
    clock.advance(200)
    assert send() == 401


def test_secrets_that_cannot_be_read_answer_503(platform: Platform) -> None:
    client = platform.client()
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    platform.fail["/v1/runtime/webhook-secrets"] = HTTPResponse(status=403)
    assert deliver(client, delivery) == (503, {"error": ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE})
    platform.fail["/v1/runtime/webhook-secrets"] = OSError("down")
    assert deliver(platform.client(), delivery) == (
        503,
        {"error": ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE},
    )
    del platform.fail["/v1/runtime/webhook-secrets"]
    platform.secrets_body = {"secrets": []}
    status, body = deliver(platform.client(), delivery)
    assert (status, body["error"]) == (503, ErrorCode.WEBHOOK_SECRET_MISSING)
    assert "message" in body
    for entry in (
        {"secret": platform.webhook_secret, "scope": "everything", "environmentIds": [None]},
        {"secret": platform.webhook_secret, "scope": "all"},
        {"secret": platform.webhook_secret, "scope": "all", "environmentIds": [""]},
        {"scope": "all", "environmentIds": [None]},
    ):
        platform.secrets_body = {"secrets": [entry]}
        fresh = platform.client()
        assert deliver(fresh, delivery) == (
            503,
            {"error": ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE},
        ), entry


def test_explicit_secrets_skip_the_platform_lookup(platform: Platform) -> None:
    client = platform.client(webhook_secrets=[SECRET])
    received: list[WebhookEvent] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(received.append)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, secret=SECRET)
    assert deliver(client, delivery)[0] == 200
    assert "/v1/runtime/webhook-secrets" not in platform.calls
    assert len(received) == 1
    assert (
        deliver(client, platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}))[0] == 401
    )


def test_client_errors_are_typed() -> None:
    error = FartherShoreError(ErrorCode.ROUTE_UNKNOWN, "no", details={"routeId": "r"})
    assert error.to_response() == (403, {"routeId": "r", "error": ErrorCode.ROUTE_UNKNOWN})
    assert str(error) == "route_unknown: no"


def test_a_failed_secrets_read_is_not_repeated_for_every_delivery(
    platform: Platform, clock: Clock
) -> None:
    clock.now = time.time()
    client = platform.client(_now=clock)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    platform.fail["/v1/runtime/webhook-secrets"] = HTTPResponse(status=503)
    for _ in range(5):
        assert deliver(client, delivery)[0] == 503
    assert platform.count("/v1/runtime/webhook-secrets") == 1
    clock.advance(5.1)
    del platform.fail["/v1/runtime/webhook-secrets"]
    assert deliver(client, delivery)[0] == 200


def test_a_delivery_that_cannot_be_authentic_costs_no_platform_call(platform: Platform) -> None:
    client = platform.client()
    stale = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, at=time.time() - 3600)
    assert deliver(client, stale) == (401, {"error": "timestamp_out_of_tolerance"})
    assert deliver(client, stale, headers={}) == (400, {"error": "missing_headers"})
    assert platform.count("/v1/runtime/webhook-secrets") == 0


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
    headers = {**delivery.headers, "webhook-id": "msg_\udcff"}
    assert deliver(client, delivery, headers=headers) == (401, {"error": "no_matching_signature"})


def test_a_number_too_large_for_a_float_does_not_raise() -> None:
    from farthershore_backend._webhook_events import _field_ok

    assert _field_ok("number", 10**400) is True
    assert _field_ok("number|null", 10**400) is True
    assert _field_ok("number", True) is False
    assert _field_ok("number", float("inf")) is False


def test_deliveries_that_arrive_during_a_secret_refresh_wait_for_it(platform: Platform) -> None:
    import threading

    from farthershore_backend import HTTPRequest

    release = threading.Event()

    def slow(request: HTTPRequest) -> HTTPResponse:
        if request.url.endswith("/v1/runtime/webhook-secrets") and platform.secrets_body:
            release.wait(5)
        return platform.transport(request)

    client = platform.client(http_client=slow)
    assert (
        deliver(client, platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}))[0] == 200
    )
    rotated = "fswh_" + base64.b64encode(b"r" * 32).decode()
    platform.secrets_body = {
        "secrets": [{"secret": rotated, "scope": "all", "environmentIds": [None]}],
        "refreshAfterSeconds": 300,
    }
    statuses: list[int] = []

    def send() -> None:
        delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {}, secret=rotated)
        statuses.append(deliver(client, delivery)[0])

    threads = [threading.Thread(target=send) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.2)
    release.set()
    for thread in threads:
        thread.join()
    assert statuses == [200, 200, 200]
    assert platform.count("/v1/runtime/webhook-secrets") == 2
