"""Usage reported after a response has started, through the middleware a builder mounts.

It is delivered on one signed call, which names the request's customer, route
and plan and the time, so that the usage appears in analytics.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from conftest import Platform
from farthershore_backend import Usage
from farthershore_backend import asgi as fs_asgi
from farthershore_backend import wsgi as fs_wsgi
from farthershore_backend.testing import Caller, member
from test_asgi import Exchange, scope
from test_testing_events import post
from test_track import Recorder
from test_wsgi import environ, run

CALL = Usage(meter="calls", values={"calls": 1})
CUSTOMER = member("org_1", "mem_1")
# A caller with a subscription to bill, and no customer named.
NO_CUSTOMER = Caller({**CUSTOMER.claims, "subscriberId": ""})

adapters = pytest.mark.parametrize("adapter", ["wsgi", "asgi"])


def late_report(adapter: str, platform: Platform, caller: Caller, **sign: Any) -> dict[str, Any]:
    """Serve a handler that reports after its response started, and return the body it sent."""
    recorder = Recorder(platform)
    fs = platform.client(http_client=recorder)

    def app(env: Any, start_response: Any) -> Any:
        start_response("200 OK", [])
        context = fs_wsgi.get_context(env)
        assert context is not None
        context.report(CALL)
        return [b"ok"]

    async def async_app(request_scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        context = fs_asgi.get_context(request_scope)
        assert context is not None
        context.report(CALL)
        await send({"type": "http.response.body", "body": b"ok"})

    if adapter == "wsgi":
        run(fs_wsgi.FartherShoreMiddleware(app, fs), environ(platform, caller=caller, **sign))
    else:
        sent = Exchange()
        middleware = fs_asgi.FartherShoreMiddleware(async_app, fs)
        asyncio.run(middleware(scope(platform, caller=caller, **sign), sent.receive, sent.send))
    assert fs.close(5) is True
    (request,) = recorder.sent
    body: dict[str, Any] = json.loads(request.body or b"")
    return body


@adapters
def test_late_usage_names_the_customer_and_the_route(adapter: str, platform: Platform) -> None:
    body = late_report(adapter, platform, CUSTOMER, request_id="req_1")
    assert (body["subscriberId"], body["routeId"]) == ("org_1", platform.route_id)
    # After the meters, where every SDK writes them.
    assert list(body) == [
        "requestId",
        "subscriptionId",
        "nonce",
        "meters",
        "subscriberId",
        "routeId",
        "compiledPlanId",
        "occurredAt",
        "measurementsVersion",
        "measurements",
    ]
    assert body["compiledPlanId"]
    reported = datetime.fromisoformat(body["occurredAt"].replace("Z", "+00:00"))
    assert abs(datetime.now(UTC) - reported) < timedelta(minutes=1)
    assert (body["requestId"], body["subscriptionId"]) == ("req_1", "sub_test")
    assert body["meters"] == {"calls": 1}
    # The platform took it as the usage of that request.
    (report,) = platform.reports
    assert (report.request_id, report.usage) == ("req_1", {"calls": {"calls": 1}})


@adapters
def test_late_usage_of_a_request_with_no_customer_names_neither(
    adapter: str, platform: Platform
) -> None:
    body = late_report(adapter, platform, NO_CUSTOMER)
    assert "subscriberId" not in body
    # The rest is for analytics, which needs the customer.
    assert not {"routeId", "compiledPlanId", "occurredAt"} & set(body)
    assert [report.usage for report in platform.reports] == [{"calls": {"calls": 1}}]


@pytest.mark.parametrize("named", ["subscriberId", "routeId", "compiledPlanId", "occurredAt"])
@pytest.mark.parametrize("value", ["", 7, None], ids=["empty", "a number", "null"])
def test_the_platform_refuses_late_usage_that_names_nothing(
    platform: Platform, named: str, value: object
) -> None:
    event = {
        "requestId": "req_1",
        "subscriptionId": "sub_test",
        "nonce": "n",
        "meters": {"calls": 1},
        "measurementsVersion": 1,
        "measurements": [{"meter": "calls", "values": {"calls": 1}}],
    }

    assert post(platform, {**event, "subscriberId": "org_1", "routeId": "route_1"})[0] == 202
    assert post(platform, {**event, named: value})[0] == 400
    assert len(platform.reports) == 1
