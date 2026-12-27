from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from conftest import CALLER, Clock, Platform, load
from farthershore_backend import (
    Client,
    ErrorCode,
    FartherShoreError,
    HTTPResponse,
    ReconcileResult,
    WebhookClaim,
    WebhookClaimState,
    WebhookEventType,
    is_portal_session,
)
from farthershore_backend._routes import (
    canonical_routes,
    normalize_path,
    path_from_template,
    surface_hash,
)
from farthershore_backend.testing import member, service

SURFACE = load("route-surface.json")
SERVED = [("POST", "/v1/widgets"), ("GET", "/v1/widgets/{id}")]


def declare(platform: Platform, routes: list[tuple[str, str]], **extra: Any) -> None:
    platform.overrides["lock"] = {"surfaceHash": surface_hash(routes), "lockVersion": 7}
    platform.overrides["routes"] = [
        {"id": f"route_{index}", "method": method, "path": path, **extra}
        for index, (method, path) in enumerate(routes)
    ]


def test_surface_hash_matches_the_platform() -> None:
    assert len(SURFACE["cases"]) > 200
    wrong = [
        case
        for case in SURFACE["cases"]
        if surface_hash([tuple(route) for route in case["routes"]]) != case["hash"]
    ]
    assert wrong == []


def test_routes_sort_the_way_the_platform_sorts_them() -> None:
    from farthershore_backend._routes import _collation_key

    assert sorted(sorted(SURFACE["sorted"]), key=_collation_key) == SURFACE["sorted"]


def test_paths_are_written_the_platform_way() -> None:
    assert normalize_path("") == "/"
    assert normalize_path("/a//b/") == "/a/b"
    assert normalize_path("/a/:id/[slug]/*/**") == "/a/{id}/{slug}/{splat}/{__fs_rest}"
    assert path_from_template("/items/{item_id:int}/{rest:path}") == "/items/{item_id}/{__fs_rest}"
    assert path_from_template("/items/<int:item_id>/<path:rest>/<name>", flask=True) == (
        "/items/{item_id}/{__fs_rest}/{name}"
    )
    assert canonical_routes([("get", "/a/"), ("GET", "/a"), ("TRACE", "/a"), ("post", "a")]) == [
        ("GET", "/a"),
        ("POST", "a"),
    ]


def test_ready_without_routes_only_loads_and_reports_health(
    platform: Platform, client: Client
) -> None:
    assert client.is_ready is False
    assert client.health().bootstrap is False
    assert client.ready() is None
    assert client.is_ready is True
    health = client.health()
    assert (health.secret_key, health.bootstrap, health.verification, health.metering) == (
        True,
        True,
        True,
        True,
    )
    assert platform.calls == ["/v1/runtime/bootstrap", "/v1/runtime/health"]
    assert platform.bodies["/v1/runtime/health"] == [{"status": "ready"}]


def test_health_reports_the_instance(platform: Platform) -> None:
    client = platform.client(instance_id="pod-7")
    client.ready()
    client.close()
    assert platform.bodies["/v1/runtime/bootstrap"][0]["instanceId"] == "pod-7"
    assert platform.bodies["/v1/runtime/bootstrap"][0]["sdkLanguage"] == "python"
    assert platform.bodies["/v1/runtime/health"] == [
        {"status": "ready", "instanceId": "pod-7"},
        {"status": "stopping", "instanceId": "pod-7"},
    ]


def test_is_ready_never_calls_the_platform(platform: Platform, client: Client) -> None:
    assert client.is_ready is False
    client.health()
    assert platform.calls == []


def test_ready_in_sync_reports_nothing(platform: Platform, client: Client) -> None:
    declare(platform, SERVED)
    result = client.ready(reversed(SERVED))
    assert result == ReconcileResult(in_sync=True)
    assert "/v1/runtime/drift" not in platform.calls


def test_ready_reports_a_difference(platform: Platform, client: Client) -> None:
    declare(platform, SERVED)
    result = client.ready([*SERVED, ("delete", "/v1/widgets/{id}/")])
    assert result is not None
    assert (result.in_sync, result.reported_drift, result.report_error) == (False, True, None)
    (report,) = platform.bodies["/v1/runtime/drift"]
    assert report == {
        "backendId": "be_test",
        "lockVersion": 7,
        "reflectedSurfaceHash": surface_hash([*SERVED, ("DELETE", "/v1/widgets/{id}")]),
        "routes": [
            {"method": "POST", "path": "/v1/widgets"},
            {"method": "GET", "path": "/v1/widgets/{id}"},
            {"method": "DELETE", "path": "/v1/widgets/{id}"},
        ],
    }
    assert platform.calls[-1] == "/v1/runtime/health"


def test_ready_confirms_pending_routes_it_serves(platform: Platform, client: Client) -> None:
    declare(platform, SERVED, pending=True)
    result = client.ready([SERVED[0]])
    assert result is not None
    assert result.confirmed_route_ids == ("route_0",)
    assert platform.bodies["/v1/runtime/health"][0] == {
        "backendId": "be_test",
        "lockVersion": 7,
        "servedRouteIds": ["route_0"],
    }
    assert result.reported_drift is True


def test_ready_never_fails_because_a_report_could_not_be_sent(
    platform: Platform, client: Client
) -> None:
    declare(platform, SERVED)
    platform.fail["/v1/runtime/drift"] = HTTPResponse(status=500)
    result = client.ready([SERVED[0]])
    assert result is not None
    assert (result.in_sync, result.reported_drift) == (False, False)
    assert "HTTP 500" in (result.report_error or "")
    platform.fail["/v1/runtime/drift"] = OSError("down")
    assert "down" in (client.ready([SERVED[0]]).report_error or "")  # type: ignore[union-attr]
    assert client.ready(object()) is None  # type: ignore[arg-type]
    assert client.is_ready


def test_ready_still_fails_fast_on_a_bad_key(platform: Platform) -> None:
    client = platform.client(secret_key="fsrt_test_wrong")
    with pytest.raises(FartherShoreError):
        client.ready(SERVED)
    assert client.is_ready is False


def test_ready_async(platform: Platform, client: Client) -> None:
    declare(platform, SERVED)
    assert asyncio.run(client.ready_async(SERVED)) == ReconcileResult(in_sync=True)


def test_route_helpers_list_what_each_framework_serves() -> None:
    from fastapi import FastAPI
    from flask import Flask
    from starlette.applications import Starlette
    from starlette.routing import Mount, Route

    from farthershore_backend import fastapi as fs_fastapi
    from farthershore_backend import flask as fs_flask
    from farthershore_backend.asgi import routes

    api = FastAPI()

    @api.post("/v1/widgets")
    def create() -> None: ...

    @api.get("/v1/widgets/{widget_id:int}")
    def read(widget_id: int) -> None: ...

    @api.api_route("/v1/files/{rest:path}", methods=["PUT", "DELETE"])
    def files(rest: str) -> None: ...

    expected = [
        ("POST", "/v1/widgets"),
        ("GET", "/v1/widgets/{widget_id}"),
        ("DELETE", "/v1/files/{__fs_rest}"),
        ("PUT", "/v1/files/{__fs_rest}"),
    ]
    assert fs_fastapi.routes(api) == expected

    root = FastAPI()

    @root.get("/healthz")
    def healthz() -> None: ...

    root.mount("/", api)
    assert routes(root) == [("GET", "/healthz"), *expected]

    async def endpoint(request: Any) -> None: ...

    starlette = Starlette(
        routes=[Route("/a", endpoint), Mount("/sub", routes=[Route("/b/{id}", endpoint)])]
    )
    assert routes(starlette) == [("GET", "/a"), ("GET", "/sub/b/{id}")]
    assert routes(object()) == []

    app = Flask(__name__)

    @app.post("/v1/widgets")
    def flask_create() -> str:
        return ""

    @app.route("/v1/widgets/<int:widget_id>", methods=["GET", "DELETE"])
    def flask_read(widget_id: int) -> str:
        return ""

    assert sorted(fs_flask.routes(app)) == [
        ("DELETE", "/v1/widgets/{widget_id}"),
        ("GET", "/v1/widgets/{widget_id}"),
        ("POST", "/v1/widgets"),
    ]


def test_the_routes_of_an_included_router_are_listed() -> None:
    """FastAPI 0.137 and newer keep an included router as one entry, without a path."""
    from fastapi import APIRouter, FastAPI, WebSocket

    from farthershore_backend.asgi import routes

    widgets = APIRouter(prefix="/widgets")

    @widgets.get("/{widget_id:int}")
    def read(widget_id: int) -> None: ...

    @widgets.websocket("/live")
    async def live(socket: WebSocket) -> None: ...

    parts = APIRouter()

    @parts.api_route("/parts/{rest:path}", methods=["PUT", "DELETE"])
    def part(rest: str) -> None: ...

    widgets.include_router(parts, prefix="/{widget_id}")
    hidden = APIRouter(include_in_schema=False)

    @hidden.get("/healthz")
    def healthz() -> None: ...

    async def endpoint(request: Any) -> None: ...

    widgets.add_route("/plain", endpoint, methods=["GET"])
    api = FastAPI()
    api.include_router(widgets, prefix="/v1")
    api.include_router(hidden)
    api.include_router(parts, include_in_schema=False)
    expected = [
        ("GET", "/v1/widgets/{widget_id}"),
        ("DELETE", "/v1/widgets/{widget_id}/parts/{__fs_rest}"),
        ("PUT", "/v1/widgets/{widget_id}/parts/{__fs_rest}"),
        # Starlette does not apply the router's own prefix to such a route.
        ("GET", "/v1/plain"),
    ]
    assert sorted(routes(api)) == sorted(expected)

    root = FastAPI()
    root.include_router(hidden)
    root.mount("/api", api)
    assert sorted(routes(root)) == sorted((method, "/api" + path) for method, path in expected)


def test_replay_protection_says_how_far_it_reaches(platform: Platform) -> None:
    default = platform.client().replay_protection
    assert (default.mode, default.cross_replica) == ("single-instance", False)

    class Shared:
        def check_and_remember(self, request_id: str) -> bool:
            return False

    shared = platform.client(nonce_store=Shared()).replay_protection
    assert (shared.mode, shared.cross_replica) == ("shared", True)


def test_is_portal_session(platform: Platform, client: Client, clock: Clock) -> None:
    session = client.verify_request(platform.request(caller=CALLER, clock=clock))
    key = member("o", "m")
    key.claims["act"] = {"sub": "key_1"}  # type: ignore[index]
    api_key = client.verify_request(platform.request(caller=key, clock=clock))
    account = client.verify_request(platform.request(caller=service("o", "sa", "k"), clock=clock))
    assert [is_portal_session(c) for c in (session, api_key, account, None)] == [
        True,
        False,
        False,
        False,
    ]


class Store:
    """An in-memory stand-in for a database-backed webhook store."""

    def __init__(self) -> None:
        self.leases: dict[str, str] = {}
        self.processed: set[str] = set()
        self.settled: list[tuple[str, str, bool]] = []
        self.fail = False
        self.saturated = False
        self.lock = threading.Lock()

    def claim(self, delivery_id: str) -> WebhookClaim:
        if self.fail:
            raise ConnectionError("store is down")
        with self.lock:
            if self.saturated:
                return WebhookClaim(WebhookClaimState.SATURATED)
            if delivery_id in self.processed:
                return WebhookClaim(WebhookClaimState.PROCESSED)
            if delivery_id in self.leases:
                return WebhookClaim(WebhookClaimState.IN_FLIGHT)
            self.leases[delivery_id] = token = f"lease-{len(self.settled)}-{delivery_id}"
            return WebhookClaim(WebhookClaimState.FRESH, token)

    def settle(self, delivery_id: str, token: str, processed: bool) -> None:
        with self.lock:
            self.settled.append((delivery_id, token, processed))
            if self.leases.get(delivery_id) != token:
                return
            del self.leases[delivery_id]
            if processed:
                self.processed.add(delivery_id)


class AsyncStore(Store):
    async def claim(self, delivery_id: str) -> WebhookClaim:  # type: ignore[override]
        await asyncio.sleep(0)
        return Store.claim(self, delivery_id)

    async def settle(self, delivery_id: str, token: str, processed: bool) -> None:  # type: ignore[override]
        await asyncio.sleep(0)
        Store.settle(self, delivery_id, token, processed)


def deliver(client: Client, delivery: Any) -> tuple[int, dict[str, Any]]:
    response = client.handle_webhook("POST", delivery.headers, delivery.body)
    return response.status, dict(response.body)


def test_a_repeated_delivery_runs_its_handler_once(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    handled: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(lambda event: handled.append(event.id))
    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED, {"subscriptionId": "sub_1"}
    )
    assert deliver(client, delivery) == (200, {"ok": True, "kind": "handled", "id": delivery.id})
    assert deliver(client, delivery) == (200, {"ok": True, "kind": "duplicate", "id": delivery.id})
    assert handled == [delivery.id]
    assert [processed for _, _, processed in store.settled] == [True]


def test_without_a_store_every_delivery_runs_its_handler(platform: Platform) -> None:
    client = platform.client()
    handled: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(lambda event: handled.append(event.id))
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    deliver(client, delivery)
    deliver(client, delivery)
    assert handled == [delivery.id] * 2


def test_a_failed_handler_releases_its_lease_for_the_retry(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    attempts: list[int] = []

    @client.on(WebhookEventType.PAYMENT_FAILED)
    def flaky(event: Any) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("database is down")

    delivery = platform.sign_webhook(WebhookEventType.PAYMENT_FAILED, {})
    assert deliver(client, delivery)[0] == 500
    assert deliver(client, delivery) == (200, {"ok": True, "kind": "handled", "id": delivery.id})
    assert deliver(client, delivery)[1]["kind"] == "duplicate"
    assert [processed for _, _, processed in store.settled] == [False, True]
    assert len(attempts) == 2


def test_a_delivery_already_being_handled_asks_for_a_retry(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    handled: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(lambda event: handled.append(event.id))
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    store.leases[delivery.id] = "someone-else"
    assert deliver(client, delivery) == (503, {"error": "in_flight", "id": delivery.id})
    assert handled == [] and store.settled == []


def test_a_store_that_cannot_answer_asks_for_a_retry(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    handled: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(lambda event: handled.append(event.id))
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    store.fail = True
    assert deliver(client, delivery) == (
        503,
        {"error": ErrorCode.STORE_UNAVAILABLE, "id": delivery.id},
    )
    assert handled == []
    store.fail, store.saturated = False, True
    assert deliver(client, delivery)[1]["kind"] == "handled"
    assert handled == [delivery.id] and store.settled == []


def test_ignored_and_unknown_events_are_remembered_too(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    for event_type, kind in (
        (WebhookEventType.PAYMENT_FAILED, "ignored"),
        ("invoice.new", "unknown_type"),
    ):
        delivery = platform.sign_webhook(event_type, {})
        assert deliver(client, delivery)[1]["kind"] == kind
        assert deliver(client, delivery)[1]["kind"] == "duplicate"


def test_an_unauthentic_delivery_never_reaches_the_store(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    forged = Platform().sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    assert deliver(client, forged)[0] == 401
    assert store.leases == {} and store.settled == []


def test_an_async_store_and_handler_work_from_both_worlds(platform: Platform) -> None:
    store = AsyncStore()
    client = platform.client(webhook_store=store)
    handled: list[str] = []

    @client.on(WebhookEventType.SUBSCRIPTION_CREATED)
    async def handle(event: Any) -> None:
        handled.append(event.id)

    first = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    assert deliver(client, first)[1]["kind"] == "handled"
    assert deliver(client, first)[1]["kind"] == "duplicate"

    async def main() -> None:
        second = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
        for kind in ("handled", "duplicate"):
            response = await client.handle_webhook_async("POST", second.headers, second.body)
            assert response.body["kind"] == kind

    asyncio.run(main())
    assert len(handled) == 2


def test_concurrent_copies_of_one_delivery_run_the_handler_once(platform: Platform) -> None:
    store = Store()
    client = platform.client(webhook_store=store)
    handled: list[str] = []
    gate = threading.Event()

    @client.on(WebhookEventType.SUBSCRIPTION_CREATED)
    def slow(event: Any) -> None:
        gate.wait(5)
        handled.append(event.id)

    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    client.ready()
    statuses: list[int] = []

    def work() -> None:
        statuses.append(deliver(client, delivery)[0])

    threads = [threading.Thread(target=work) for _ in range(16)]
    for thread in threads:
        thread.start()
    while len(statuses) < 15:
        threading.Event().wait(0.01)
    gate.set()
    for thread in threads:
        thread.join()
    assert handled == [delivery.id]
    assert sorted(statuses) == [200] + [503] * 15


def test_sync_verification_is_safe_under_threads(platform: Platform) -> None:
    client = platform.client()
    repeated = platform.request(caller=CALLER)
    outcomes: list[str] = []
    lock = threading.Lock()

    def work(index: int) -> None:
        for _ in range(25):
            for request in (repeated, platform.request(caller=CALLER)):
                try:
                    client.verify_request(request)
                    code = "ok"
                except FartherShoreError as error:
                    code = error.code
                if request is not repeated:
                    code = "fresh:" + code
                with lock:
                    outcomes.append(code)
            if index == 0:
                client._bootstrap.refresh()

    threads = [threading.Thread(target=work, args=(index,)) for index in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("ok") == 1
    assert outcomes.count(ErrorCode.REPLAYED_NONCE) == 12 * 25 - 1
    assert outcomes.count("fresh:ok") == 12 * 25
    assert platform.count("/v1/runtime/bootstrap") >= 2
