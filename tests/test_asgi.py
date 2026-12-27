from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from conftest import CALLER, Platform
from farthershore_backend import (
    MAX_BODY_BYTES,
    ErrorCode,
    FartherShoreError,
    Transport,
    Usage,
    WebhookEvent,
    WebhookEventType,
    require_principal,
)
from farthershore_backend.asgi import FartherShoreMiddleware, get_context


class Exchange:
    """Drives one ASGI request and records what the app and the client saw."""

    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        if messages is None:
            messages = body_messages(b"")
        self.inbound = list(messages)
        self.received = 0
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        self.received += 1
        if self.inbound:
            return self.inbound.pop(0)
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int:
        return self.sent[0]["status"]

    @property
    def headers(self) -> dict[str, str]:
        return {name.decode(): value.decode() for name, value in self.sent[0]["headers"]}

    @property
    def body(self) -> bytes:
        return b"".join(message.get("body", b"") for message in self.sent[1:])

    @property
    def json(self) -> Any:
        return json.loads(self.body)


def scope(
    platform: Platform,
    method: str = "POST",
    target: str = "/v1/echo",
    *,
    body: bytes = b"",
    signed: bool = True,
    extra: dict[str, str] | None = None,
    **sign: Any,
) -> dict[str, Any]:
    path, _, query = target.partition("?")
    headers: dict[str, str] = {}
    if signed:
        headers = platform.sign(method, target, body=body, **sign)
    headers.update(extra or {})
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
    }


def body_messages(*chunks: bytes) -> list[dict[str, Any]]:
    return [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]


async def ok(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def run(app: Any, request_scope: dict[str, Any], exchange: Exchange) -> Exchange:
    asyncio.run(app(request_scope, exchange.receive, exchange.send))
    return exchange


def test_the_app_reads_the_body_again_and_then_sees_the_disconnect(platform: Platform) -> None:
    seen: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.extend([await receive(), await receive()])
        await ok(scope, receive, send)

    exchange = Exchange(body_messages(b'{"q"', b":1}"))
    run(FartherShoreMiddleware(app, platform.client()), scope(platform, body=b'{"q":1}'), exchange)
    assert exchange.status == 200
    assert seen == [
        {"type": "http.request", "body": b'{"q":1}', "more_body": False},
        {"type": "http.disconnect"},
    ]


def test_a_body_something_read_first_is_refused_as_that(platform: Platform) -> None:
    """A wrapper that read the body leaves only the disconnect behind it."""
    ran: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        ran.append("app")
        await ok(scope, receive, send)

    exchange = Exchange([])
    run(FartherShoreMiddleware(app, platform.client()), scope(platform, body=b'{"q":1}'), exchange)
    assert (exchange.status, exchange.json) == (400, {"error": ErrorCode.RAW_BODY_UNAVAILABLE})
    assert ran == []


def test_a_caller_that_has_gone_is_not_answered(platform: Platform) -> None:
    """Sending fails once the caller has gone: the request still fails closed."""
    ran: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        ran.append("app")

    class Gone(Exchange):
        async def send(self, message: dict[str, Any]) -> None:
            raise OSError("the connection is closed")

    request = scope(platform, body=b'{"q":1}')
    with pytest.raises(OSError, match="closed"):
        run(FartherShoreMiddleware(app, platform.client()), request, Gone([]))
    assert ran == []


def test_an_unsigned_request_is_refused_before_its_body_is_read(platform: Platform) -> None:
    exchange = Exchange(body_messages(b"x" * 100))
    run(FartherShoreMiddleware(ok, platform.client()), scope(platform, signed=False), exchange)
    assert (exchange.status, exchange.json) == (401, {"error": ErrorCode.MISSING_SIGNATURE})
    assert exchange.headers["content-type"] == "application/json; charset=utf-8"
    assert exchange.received == 0
    assert platform.calls == []


def test_a_declared_length_over_the_ceiling_is_refused_without_reading(
    platform: Platform,
) -> None:
    exchange = Exchange(body_messages(b"x"))
    request = scope(platform, extra={"content-length": str(MAX_BODY_BYTES + 1)})
    run(FartherShoreMiddleware(ok, platform.client()), request, exchange)
    assert (exchange.status, exchange.json) == (413, {"error": ErrorCode.BODY_TOO_LARGE})
    assert exchange.received == 0


def test_reading_stops_once_a_streamed_body_passes_the_ceiling(platform: Platform) -> None:
    megabyte = b"x" * (1024 * 1024)
    exchange = Exchange(body_messages(*[megabyte] * 20))
    run(FartherShoreMiddleware(ok, platform.client()), scope(platform), exchange)
    assert (exchange.status, exchange.json) == (413, {"error": ErrorCode.BODY_TOO_LARGE})
    assert exchange.received == 11


def test_an_exempt_body_is_left_for_the_app(platform: Platform) -> None:
    read: list[bytes] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        read.append((await receive())["body"])
        await ok(scope, receive, send)

    exchange = Exchange(body_messages(b"12345"))
    request = scope(
        platform,
        content_type="application/octet-stream",
        extra={"content-type": "application/octet-stream"},
    )
    run(FartherShoreMiddleware(app, platform.client()), request, exchange)
    assert exchange.status == 200
    assert read == [b"12345"]


def test_the_handler_sees_the_context_and_no_platform_headers(platform: Platform) -> None:
    seen: dict[str, Any] = {}

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen["headers"] = [name for name, _ in scope["headers"]]
        seen["context"] = get_context(scope)
        seen["state"] = dict(scope["state"])
        await ok(scope, receive, send)

    request = scope(
        platform,
        caller=CALLER,
        extra={
            "x-custom": "1",
            "X-FS-Sneaky": "1",
            "X_Fs_Context": "forged",
            "x_fs_business_id": "b",
        },
    )
    request["state"] = {"db": "pool"}
    run(FartherShoreMiddleware(app, platform.client()), request, Exchange())
    assert seen["headers"] == [b"x-custom"]
    assert seen["context"].principal.org_id == "org-1"
    assert seen["state"]["db"] == "pool"
    assert "farthershore" not in request["state"]
    assert any(name == b"x-fs-signature-v2" for name, _ in request["headers"])


def test_usage_headers_replace_any_the_app_set_itself(platform: Platform) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        require_principal(get_context(scope)).report(Usage(meter="calls", values={"calls": 1}))
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"X-Fs-Metering", b"forged"), (b"x-other", b"kept")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    exchange = run(
        FartherShoreMiddleware(app, platform.client()), scope(platform, caller=CALLER), Exchange()
    )
    names = [name for name, _ in exchange.sent[0]["headers"]]
    assert names.count(b"x-fs-metering") == 1 and b"X-Fs-Metering" not in names
    assert exchange.headers["x-other"] == "kept"
    assert platform.header_usage(exchange.headers) == {"calls": {"calls": 1}}


def test_an_error_raised_before_the_response_is_answered(platform: Platform) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        require_principal(get_context(scope), permission="admin:write")

    exchange = run(
        FartherShoreMiddleware(app, platform.client()), scope(platform, caller=CALLER), Exchange()
    )
    assert (exchange.status, exchange.json) == (403, {"error": ErrorCode.PERMISSION_DENIED})


def test_an_error_raised_after_the_response_started_propagates(platform: Platform) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        require_principal(get_context(scope), permission="admin:write")

    with pytest.raises(FartherShoreError):
        run(
            FartherShoreMiddleware(app, platform.client()),
            scope(platform, caller=CALLER),
            Exchange(),
        )


def test_other_errors_propagate_and_the_meter_is_still_settled(platform: Platform) -> None:
    client = platform.client()

    async def app(scope: Any, receive: Any, send: Any) -> None:
        get_context(scope).meter_stream().add(Usage(meter="tokens", values={"output_tokens": 3}))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run(FartherShoreMiddleware(app, client), scope(platform, caller=CALLER), Exchange())
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 3}}]


def test_a_cancelled_request_still_settles_its_meter(platform: Platform) -> None:
    client = platform.client()
    started = asyncio.Event()

    async def app(scope: Any, receive: Any, send: Any) -> None:
        get_context(scope).meter_stream().add(Usage(meter="tokens", values={"output_tokens": 4}))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        started.set()
        await asyncio.Event().wait()

    async def main() -> None:
        exchange = Exchange()
        middleware = FartherShoreMiddleware(app, client)
        task = asyncio.ensure_future(
            middleware(scope(platform, caller=CALLER), exchange.receive, exchange.send)
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 4}}]


def test_the_path_is_taken_as_sent(platform: Platform) -> None:
    target = "/v1/files/a%2Fb%20c?q=a+b%26c&x=%E2%9C%93"
    request = scope(platform, "GET", target)
    request["path"] = "/v1/files/a/b c"
    assert run(FartherShoreMiddleware(ok, platform.client()), request, Exchange()).status == 200

    with_query = scope(platform, "GET", target)
    with_query["raw_path"] = target.encode()
    assert run(FartherShoreMiddleware(ok, platform.client()), with_query, Exchange()).status == 200

    no_raw = scope(platform, "GET", "/v1/a%20b")
    no_raw["path"], no_raw["raw_path"] = "/v1/a b", None
    assert run(FartherShoreMiddleware(ok, platform.client()), no_raw, Exchange()).status == 200

    decoded = scope(platform, "GET", "/v1/files/a%2Fb")
    decoded["raw_path"] = b"/v1/files/a/b"
    refused = run(FartherShoreMiddleware(ok, platform.client()), decoded, Exchange())
    assert refused.json == {"error": ErrorCode.BAD_SIGNATURE}


def test_the_first_of_a_repeated_header_is_used(platform: Platform) -> None:
    request = scope(platform)
    request["headers"].append((b"x-fs-signature-v2", b"A" * 86))
    assert run(FartherShoreMiddleware(ok, platform.client()), request, Exchange()).status == 200
    request = scope(platform)
    request["headers"].insert(0, (b"X-FS-Signature-V2", b"A" * 86))
    exchange = run(FartherShoreMiddleware(ok, platform.client()), request, Exchange())
    assert exchange.json == {"error": ErrorCode.BAD_SIGNATURE}


def test_lifespan_and_already_verified_requests_pass_through(platform: Platform) -> None:
    calls: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        calls.append(scope["type"])

    middleware = FartherShoreMiddleware(app, platform.client())
    run(middleware, {"type": "lifespan"}, Exchange())
    nested = FartherShoreMiddleware(middleware, platform.client())
    run(nested, scope(platform), Exchange())
    assert calls == ["lifespan", "http"]


def test_a_websocket_handshake_is_verified(platform: Platform) -> None:
    accepted: list[Any] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        accepted.append(get_context(scope))
        assert not any(name.startswith(b"x-fs-") for name, _ in scope["headers"])
        await send({"type": "websocket.accept"})

    middleware = FartherShoreMiddleware(app, platform.client())
    signed = {**scope(platform, "GET", "/v1/socket", caller=CALLER), "type": "websocket"}
    exchange = run(middleware, signed, Exchange())
    assert exchange.sent == [{"type": "websocket.accept"}]
    assert accepted[0].principal.org_id == "org-1"

    unsigned = {**scope(platform, "GET", "/v1/socket", signed=False), "type": "websocket"}
    exchange = run(middleware, unsigned, Exchange())
    assert exchange.sent == [{"type": "websocket.close", "code": 1008}]
    assert len(accepted) == 1


def test_a_client_that_goes_away_while_sending_is_dropped_quietly(platform: Platform) -> None:
    exchange = Exchange([{"type": "http.request", "body": b"x", "more_body": True}])
    run(FartherShoreMiddleware(ok, platform.client()), scope(platform, body=b"xy"), exchange)
    assert exchange.sent == []


def test_webhooks_are_answered_by_the_middleware(platform: Platform) -> None:
    client = platform.client()
    received: list[WebhookEvent] = []

    @client.on(WebhookEventType.SUBSCRIPTION_CREATED)
    async def handle(event: WebhookEvent) -> None:
        received.append(event)

    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED, {"subscriptionId": "sub_1"}
    )
    request = scope(platform, "POST", "/_fs/webhooks", signed=False, extra=dict(delivery.headers))
    reached: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])

    middleware = FartherShoreMiddleware(app, client)
    exchange = run(middleware, request, Exchange(body_messages(delivery.body)))
    assert (exchange.status, exchange.json["kind"]) == (200, "handled")
    assert [event.id for event in received] == [delivery.id]

    wrong = scope(platform, "GET", "/_fs/webhooks", signed=False)
    exchange = run(middleware, wrong, Exchange())
    assert (exchange.status, exchange.json) == (405, {"error": ErrorCode.METHOD_NOT_ALLOWED})
    assert exchange.headers["allow"] == "POST"

    big = scope(platform, "POST", "/_fs/webhooks", signed=False)
    exchange = run(middleware, big, Exchange(body_messages(*[b"x" * 600_000] * 2)))
    assert (exchange.status, exchange.json) == (413, {"error": ErrorCode.PAYLOAD_TOO_LARGE})
    declared = scope(
        platform, "POST", "/_fs/webhooks", signed=False, extra={"content-length": "9999999"}
    )
    exchange = run(middleware, declared, Exchange(body_messages(b"x")))
    assert exchange.status == 413 and exchange.received == 0
    assert reached == []


def test_a_sync_webhook_handler_runs_off_the_event_loop(platform: Platform) -> None:
    client = platform.client()
    loops: list[bool] = []

    @client.on(WebhookEventType.SUBSCRIPTION_CREATED)
    def handle(event: WebhookEvent) -> None:
        try:
            asyncio.get_running_loop()
            loops.append(True)
        except RuntimeError:
            loops.append(False)

    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    response = asyncio.run(client.handle_webhook_async("POST", delivery.headers, delivery.body))
    assert response.status == 200
    assert loops == [False]


def test_a_warm_client_verifies_without_leaving_the_event_loop(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = platform.client()
    hops: list[str] = []
    real = asyncio.to_thread

    async def counting(function: Any, *args: Any, **kwargs: Any) -> Any:
        hops.append(getattr(function, "__name__", "?"))
        return await real(function, *args, **kwargs)

    async def main() -> None:
        first = await client.verify_request_async(platform.request(caller=CALLER))
        calls = len(platform.calls)
        monkeypatch.setattr(asyncio, "to_thread", counting)
        monkeypatch.setattr(
            asyncio.get_running_loop(), "run_in_executor", lambda *a: pytest.fail("left the loop")
        )
        for _ in range(10):
            await client.verify_request_async(platform.request(caller=CALLER))
        assert hops == []
        assert len(platform.calls) == calls
        monkeypatch.undo()
        reporter = first._reporter
        submit = reporter.submit
        monkeypatch.setattr(reporter, "submit", lambda work: hops.append("report") or submit(work))
        assert (
            await first.report_async(Usage(meter="calls", values={"calls": 1}))
        ).transport == Transport.POST_STREAM
        assert hops == ["report"]

    asyncio.run(main())
    assert len(platform.reports) == 1


def test_concurrent_first_requests_share_one_load(platform: Platform) -> None:
    import time

    def slow(request: Any) -> Any:
        time.sleep(0.05)
        return platform.transport(request)

    client = platform.client(http_client=slow)

    threads: list[int] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        submit = loop.run_in_executor

        def counting(*args: Any) -> Any:
            threads.append(1)
            return submit(*args)

        loop.run_in_executor = counting  # type: ignore[method-assign]
        requests = [platform.request(caller=CALLER) for _ in range(200)]
        contexts = await asyncio.gather(*(client.verify_request_async(r) for r in requests))
        assert len({context.request_id for context in contexts}) == 200

    asyncio.run(main())
    assert platform.count("/v1/runtime/bootstrap") == 1
    # Two hundred waiting requests take one worker thread, not two hundred.
    assert len(threads) == 1


def test_a_repeated_request_id_is_accepted_once_under_concurrency(platform: Platform) -> None:
    client = platform.client()

    async def main() -> list[Any]:
        await client.verify_request_async(platform.request())
        request = platform.request(caller=CALLER)
        return await asyncio.gather(
            *(client.verify_request_async(request) for _ in range(100)), return_exceptions=True
        )

    results = asyncio.run(main())
    refused = [r for r in results if isinstance(r, FartherShoreError)]
    assert len(results) - len(refused) == 1
    assert {error.code for error in refused} == {ErrorCode.REPLAYED_NONCE}


def test_a_large_body_is_hashed_off_the_event_loop(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = platform.client()
    hops: list[str] = []
    real = asyncio.to_thread

    async def counting(function: Any, *args: Any, **kwargs: Any) -> Any:
        hops.append(function.__name__)
        return await real(function, *args, **kwargs)

    async def main() -> None:
        await client.verify_request_async(platform.request())
        monkeypatch.setattr(asyncio, "to_thread", counting)
        await client.verify_request_async(platform.request(body=b"x" * (256 * 1024)))
        assert hops == []
        await client.verify_request_async(platform.request(body=b"x" * (256 * 1024 + 1)))
        assert hops == ["_check"]

    asyncio.run(main())


def test_an_unknown_route_refreshes_off_the_event_loop(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = platform.client()
    hops: list[str] = []
    real = asyncio.to_thread

    async def counting(function: Any, *args: Any, **kwargs: Any) -> Any:
        hops.append(function.__name__)
        return await real(function, *args, **kwargs)

    async def main() -> None:
        await client.verify_request_async(platform.request())
        monkeypatch.setattr(asyncio, "to_thread", counting)
        platform.overrides["routes"] = [{"id": "route_new"}]
        context = await client.verify_request_async(platform.request(route_id="route_new"))
        assert context.route_id == "route_new"
        assert hops == ["_check"]

    asyncio.run(main())
    assert platform.count("/v1/runtime/bootstrap") == 2


class AsyncStore:
    def __init__(self) -> None:
        self.seen: set[str] = set()

    async def check_and_remember(self, request_id: str) -> bool:
        await asyncio.sleep(0)
        seen = request_id in self.seen
        self.seen.add(request_id)
        return seen


class SyncStore:
    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.on_loop: list[bool] = []

    def check_and_remember(self, request_id: str) -> bool:
        try:
            asyncio.get_running_loop()
            self.on_loop.append(True)
        except RuntimeError:
            self.on_loop.append(False)
        seen = request_id in self.seen
        self.seen.add(request_id)
        return seen


def test_an_async_replay_store_is_awaited(platform: Platform) -> None:
    client = platform.client(nonce_store=AsyncStore())
    request = platform.request()

    async def main() -> None:
        await client.verify_request_async(request)
        with pytest.raises(FartherShoreError) as replay:
            await client.verify_request_async(request)
        assert replay.value.code == ErrorCode.REPLAYED_NONCE

    asyncio.run(main())
    with pytest.raises(TypeError):
        client.verify_request(platform.request())


def test_a_blocking_replay_store_runs_off_the_event_loop(platform: Platform) -> None:
    store = SyncStore()
    client = platform.client(nonce_store=store)
    request = platform.request()

    async def main() -> None:
        await client.verify_request_async(request)
        with pytest.raises(FartherShoreError):
            await client.verify_request_async(request)

    asyncio.run(main())
    assert store.on_loop == [False, False]


def test_async_lifecycle(platform: Platform) -> None:
    client = platform.client()

    async def main() -> None:
        await client.ready_async()
        assert await client.close_async() is True

    asyncio.run(main())
    assert platform.calls == ["/v1/runtime/bootstrap", "/v1/runtime/health", "/v1/runtime/health"]


def test_stream_meter_end_async(platform: Platform) -> None:
    from farthershore_backend import IncomingRequest
    from farthershore_backend.adapter import ResponseState

    client = platform.client()

    async def main() -> None:
        for started in (False, True):
            state = ResponseState()
            signed = platform.request(caller=CALLER)
            context = await client.verify_request_async(
                IncomingRequest(
                    method=signed.method, path=signed.path, headers=signed.headers, response=state
                )
            )
            meter = context.meter_stream()
            meter.add(Usage(meter="tokens", values={"output_tokens": 2}))
            expected = Transport.RESPONSE_HEADERS
            if started:
                state.start()
                expected = Transport.POST_STREAM
            result = await meter.end_async()
            assert result.transport is expected
            assert (await meter.abort_async()) == result

    asyncio.run(main())
    assert len(platform.reports) == 1


def test_the_middleware_takes_the_client_explicitly() -> None:
    with pytest.raises(TypeError):
        FartherShoreMiddleware(ok)  # type: ignore[call-arg]


@pytest.mark.parametrize("kind", ["http", "websocket"])
def test_a_refusal_is_logged_even_when_the_caller_has_gone(
    kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("a refused request reached the app")

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        raise ConnectionResetError

    scope = {
        "type": kind,
        "method": "GET",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [],
    }
    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    guarded = FartherShoreMiddleware(app, client=Platform().client())
    with pytest.raises(ConnectionResetError):
        asyncio.run(guarded(scope, receive, send))
    assert "request rejected (missing_signature)" in caplog.text
