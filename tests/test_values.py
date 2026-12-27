from __future__ import annotations

import json
import time
from typing import Any

import pytest

from conftest import CALLER, Platform
from farthershore_backend import (
    CredentialKind,
    EnvironmentKind,
    ErrorCode,
    FartherShoreError,
    MemberVia,
    ReplayMode,
    SubjectKind,
    Transport,
    Usage,
    WebhookClaim,
    WebhookClaimState,
    WebhookEventType,
    WebhookVerificationError,
    WebhookVerificationReason,
    credential_kind,
    verify_webhook,
)
from farthershore_backend.testing import member, service


def test_a_value_is_its_wire_string() -> None:
    assert ErrorCode.ROUTE_UNKNOWN == "route_unknown"
    assert str(ErrorCode.ROUTE_UNKNOWN) == "route_unknown"
    assert f"{WebhookEventType.BALANCE_LOW}" == "balance.low"
    assert json.dumps({"error": ErrorCode.BAD_SIGNATURE}) == '{"error": "bad_signature"}'
    assert {"payment.failed": 1}[WebhookEventType.PAYMENT_FAILED] == 1
    assert {WebhookEventType.PAYMENT_FAILED: 1}["payment.failed"] == 1
    assert ReplayMode.SINGLE_INSTANCE == "single-instance"


def test_errors_take_a_code_not_a_string() -> None:
    with pytest.raises(TypeError):
        FartherShoreError("route_unknown", "no")  # type: ignore[arg-type]
    error = FartherShoreError(ErrorCode.ROUTE_UNKNOWN, "no", details={"routeId": "r"})
    assert error.code is ErrorCode.ROUTE_UNKNOWN
    assert error.to_response() == (403, {"routeId": "r", "error": "route_unknown"})


def test_handlers_are_registered_by_event_type_not_string(platform: Platform) -> None:
    client = platform.client()
    with pytest.raises(TypeError, match="WebhookEventType"):
        client.on("subscription.created")  # type: ignore[call-overload]
    received: list[Any] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(received.append)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    assert client.handle_webhook("POST", delivery.headers, delivery.body).status == 200
    assert received[0].type == WebhookEventType.SUBSCRIPTION_CREATED


def test_a_store_claim_is_typed(platform: Platform) -> None:
    with pytest.raises(TypeError):
        WebhookClaim("fresh", "t")  # type: ignore[arg-type]

    class Spelled:
        def claim(self, delivery_id: str) -> Any:
            return {"state": "fresh", "token": "t"}

        def settle(self, delivery_id: str, token: str, processed: bool) -> None:
            raise AssertionError("never settled")

    client = platform.client(webhook_store=Spelled())
    handled: list[Any] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(handled.append)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    response = client.handle_webhook("POST", delivery.headers, delivery.body)
    assert (response.status, response.body["error"]) == (503, "store_unavailable")
    assert handled == []
    assert WebhookClaim(WebhookClaimState.IN_FLIGHT).token is None


def test_what_the_sdk_reports_is_typed(platform: Platform, client: Any, clock: Any) -> None:
    context = client.verify_request(platform.request(caller=CALLER, clock=clock))
    assert context.principal.subject.kind is SubjectKind.MEMBER
    assert context.environment.kind is EnvironmentKind.PRODUCTION
    assert (
        context.report(Usage(meter="calls", values={"calls": 1})).transport is Transport.POST_STREAM
    )
    assert client.replay_protection.mode is ReplayMode.SINGLE_INSTANCE

    portal = client.verify_request(platform.request(caller=member("o", "m"), clock=clock))
    assert portal.principal.subject.via is MemberVia.SESSION
    assert credential_kind(portal) is CredentialKind.PORTAL_SESSION
    robot = client.verify_request(platform.request(caller=service("o", "s", "k"), clock=clock))
    assert robot.principal.subject.kind is SubjectKind.SERVICE
    assert credential_kind(robot) is CredentialKind.API_KEY


def test_webhook_rejections_are_typed() -> None:
    with pytest.raises(WebhookVerificationError) as caught:
        verify_webhook(b"{}", {}, "fsrt_test_key", now=time.time())
    assert caught.value.reason is WebhookVerificationReason.MISSING_HEADERS
