from __future__ import annotations

import io
import json
import sys
from typing import Any

import pytest

from conftest import CALLER, Platform
from farthershore_backend import (
    MAX_BODY_BYTES,
    ErrorCode,
    FartherShoreError,
    Usage,
    WebhookEventType,
    require_principal,
    wsgi,
)
from farthershore_backend.wsgi import FartherShoreMiddleware, get_context


class Exchange:
    def __init__(self) -> None:
        self.status = ""
        self.headers: list[tuple[str, str]] = []
        self.exc_info: Any = None
        self.written: list[bytes] = []
        self.starts = 0

    def start_response(self, status: str, headers: list[tuple[str, str]], exc_info: Any = None):
        self.starts += 1
        self.status, self.headers, self.exc_info = status, headers, exc_info
        return self.written.append

    @property
    def code(self) -> int:
        return int(self.status.split()[0])

    def header_map(self) -> dict[str, str]:
        return dict(self.headers)


def environ(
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
    env: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "SCRIPT_NAME": "",
        "PATH_INFO": path,
        "RAW_URI": target,
        "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }
    for name, value in headers.items():
        key = name.upper().replace("-", "_")
        if key not in ("CONTENT_TYPE", "CONTENT_LENGTH"):
            key = "HTTP_" + key
        env[key] = value
    return env


def ok(env: Any, start_response: Any) -> Any:
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"ok"]


def run(app: Any, env: dict[str, Any]) -> tuple[Exchange, bytes]:
    exchange = Exchange()
    result = app(env, exchange.start_response)
    try:
        body = b"".join(result)
    finally:
        close = getattr(result, "close", None)
        if close is not None:
            close()
    return exchange, b"".join(exchange.written) + body


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (
            {"RAW_URI": "/a%2Fb?x=%20", "PATH_INFO": "/a/b", "QUERY_STRING": "x=%20"},
            ("/a%2Fb", "x=%20"),
        ),
        ({"REQUEST_URI": "/a%2Fb", "PATH_INFO": "/a/b"}, ("/a%2Fb", "")),
        ({"RAW_URI": "http://host/a", "PATH_INFO": "/a", "QUERY_STRING": "q=1"}, ("/a", "q=1")),
        ({"PATH_INFO": "/a b/100%", "QUERY_STRING": "q=a+b"}, ("/a%20b/100%25", "q=a+b")),
        ({"SCRIPT_NAME": "/api", "PATH_INFO": "/v1"}, ("/api/v1", "")),
        ({"PATH_INFO": "/caf\xc3\xa9"}, ("/caf%C3%A9", "")),
        ({"PATH_INFO": ""}, ("/", "")),
        ({"RAW_URI": "/caf\xc3\xa9?q=\xc3\xa9"}, ("/café", "q=é")),
    ],
)
def test_the_request_target_as_sent(env: dict[str, str], expected: tuple[str, str]) -> None:
    assert wsgi.target(env) == expected


def test_headers_are_read_from_the_environ() -> None:
    found = wsgi.headers(
        {
            "HTTP_X_FS_SIGNATURE_V2": "sig",
            "HTTP_X_FS_ENVIRONMENT_ID": "",
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": "",
            "HTTP_ACCEPT": "*/*",
            "wsgi.version": (1, 0),
            "SERVER_NAME": "x",
        }
    )
    assert found == {
        "x-fs-signature-v2": "sig",
        "x-fs-environment-id": "",
        "content-type": "application/json",
        "accept": "*/*",
    }


def test_the_body_is_read_and_left_readable() -> None:
    env: dict[str, Any] = {"CONTENT_LENGTH": "5", "wsgi.input": io.BytesIO(b"12345extra")}
    assert wsgi.read_body(env, 10) == b"12345"
    assert env["wsgi.input"].read() == b"12345"

    chunked: dict[str, Any] = {"wsgi.input": io.BytesIO(b"abc"), "wsgi.input_terminated": True}
    assert wsgi.read_body(chunked, 10) == b"abc"
    assert (chunked["CONTENT_LENGTH"], chunked["wsgi.input"].read()) == ("3", b"abc")

    # With no declared body the verified body is empty, so that is all the
    # app may read, whatever the stream holds.
    smuggled: dict[str, Any] = {"wsgi.input": io.BytesIO(b'{"amount": 1000000}')}
    assert wsgi.read_body(smuggled, 10) == b""
    assert (smuggled["CONTENT_LENGTH"], smuggled["wsgi.input"].read()) == ("0", b"")


def test_a_body_over_the_limit_is_not_buffered() -> None:
    stream = io.BytesIO(b"x" * 100)
    assert wsgi.read_body({"CONTENT_LENGTH": "11", "wsgi.input": stream}, 10) is None
    assert stream.tell() == 0
    chunked = io.BytesIO(b"x" * 100)
    assert wsgi.read_body({"wsgi.input": chunked, "wsgi.input_terminated": True}, 10) is None
    assert chunked.tell() == 11


def test_an_unsigned_request_is_refused_without_buffering_its_body(platform: Platform) -> None:
    large = environ(platform, body=b"x" * (1024 * 1024), signed=False)
    exchange, body = run(FartherShoreMiddleware(ok, platform.client()), large)
    assert (exchange.code, json.loads(body)) == (401, {"error": ErrorCode.MISSING_SIGNATURE})
    assert exchange.header_map()["Content-Type"] == "application/json; charset=utf-8"
    assert large["wsgi.input"].tell() == 0
    assert platform.calls == []


def test_a_small_unread_body_is_discarded_so_the_refusal_is_not_lost(platform: Platform) -> None:
    small = environ(platform, body=b"x" * 50, signed=False)
    stream = small["wsgi.input"]
    exchange, _ = run(FartherShoreMiddleware(ok, platform.client()), small)
    assert exchange.code == 401
    assert small["wsgi.input"] is stream and stream.tell() == 50


def test_a_declared_length_over_the_ceiling_is_refused_without_reading(
    platform: Platform,
) -> None:
    env = environ(platform)
    env["CONTENT_LENGTH"] = str(MAX_BODY_BYTES + 1)
    env["wsgi.input"] = io.BytesIO(b"x" * 10)
    exchange, body = run(FartherShoreMiddleware(ok, platform.client()), env)
    assert (exchange.code, json.loads(body)) == (413, {"error": ErrorCode.BODY_TOO_LARGE})
    assert env["wsgi.input"].tell() == 0


def test_a_body_read_before_the_middleware_is_refused(platform: Platform) -> None:
    # Signed as having no body. A body was added on the way, and middleware
    # mounted in front read and kept it, leaving nothing to verify.
    added = b'{"admin":true}'
    env = environ(platform)
    env["CONTENT_LENGTH"] = str(len(added))
    env["wsgi.input"] = io.BytesIO(added)
    env["wsgi.input"].read()
    ran: list[bool] = []

    def app(environ: Any, start_response: Any) -> Any:
        ran.append(True)
        return ok(environ, start_response)

    exchange, body = run(FartherShoreMiddleware(app, platform.client()), env)
    assert (exchange.code, json.loads(body)) == (400, {"error": ErrorCode.RAW_BODY_UNAVAILABLE})
    assert ran == []


def test_an_exempt_body_is_left_for_the_app(platform: Platform) -> None:
    env = environ(
        platform,
        body=b"12345",
        content_type="multipart/form-data; boundary=x",
        extra={"content-type": "multipart/form-data; boundary=x"},
    )
    stream = env["wsgi.input"]
    exchange, _ = run(FartherShoreMiddleware(ok, platform.client()), env)
    assert exchange.code == 200
    assert env["wsgi.input"] is stream and stream.tell() == 0


def test_the_handler_sees_the_context_and_no_platform_headers(platform: Platform) -> None:
    seen: dict[str, Any] = {}

    def app(env: Any, start_response: Any) -> Any:
        seen["platform"] = [key for key in env if "X_FS" in key]
        seen["context"] = get_context(env)
        seen["body"] = env["wsgi.input"].read()
        seen["custom"] = env["HTTP_X_CUSTOM"]
        return ok(env, start_response)

    env = environ(platform, body=b'{"q":1}', caller=CALLER, extra={"x-custom": "1"})
    run(FartherShoreMiddleware(app, client=platform.client()), env)
    assert seen["platform"] == []
    assert seen["context"].principal.org_id == "org-1"
    assert (seen["body"], seen["custom"]) == (b'{"q":1}', "1")


def test_usage_headers_replace_any_the_app_set_itself(platform: Platform) -> None:
    def app(env: Any, start_response: Any) -> Any:
        require_principal(get_context(env)).report(Usage(meter="calls", values={"calls": 1}))
        start_response("200 OK", [("X-Fs-Metering", "forged"), ("X-Other", "kept")])
        return [b""]

    exchange, _ = run(
        FartherShoreMiddleware(app, client=platform.client()), environ(platform, caller=CALLER)
    )
    names = [name for name, _ in exchange.headers]
    assert names.count("x-fs-metering") == 1 and "X-Fs-Metering" not in names
    assert exchange.header_map()["X-Other"] == "kept"
    assert platform.header_usage(exchange.header_map()) == {"calls": {"calls": 1}}


def test_usage_reported_after_start_response_is_delivered(platform: Platform) -> None:
    client = platform.client()

    def app(env: Any, start_response: Any) -> Any:
        start_response("200 OK", [])
        require_principal(get_context(env)).report(Usage(meter="calls", values={"calls": 1}))
        return [b"ok"]

    exchange, _ = run(FartherShoreMiddleware(app, client), environ(platform, caller=CALLER))
    assert platform.header_usage(exchange.header_map()) is None
    assert [report.usage for report in platform.reports] == [{"calls": {"calls": 1}}]


def test_an_error_raised_before_the_response_is_answered(platform: Platform) -> None:
    def app(env: Any, start_response: Any) -> Any:
        require_principal(get_context(env), permission="admin:write")

    def lazy(env: Any, start_response: Any) -> Any:
        require_principal(get_context(env), permission="admin:write")
        yield b"never"

    for handler in (app, lazy):
        exchange, body = run(
            FartherShoreMiddleware(handler, platform.client()), environ(platform, caller=CALLER)
        )
        assert (exchange.code, json.loads(body)) == (403, {"error": ErrorCode.PERMISSION_DENIED})


def test_an_error_raised_after_the_response_started_propagates(platform: Platform) -> None:
    def app(env: Any, start_response: Any) -> Any:
        start_response("200 OK", [])
        yield b"partial"
        raise FartherShoreError(ErrorCode.PERMISSION_DENIED, "late")

    exchange = Exchange()
    result = FartherShoreMiddleware(app, client=platform.client())(
        environ(platform, caller=CALLER), exchange.start_response
    )
    with pytest.raises(FartherShoreError):
        b"".join(result)
    assert exchange.starts == 1


def test_start_response_passes_exc_info_and_write_through(platform: Platform) -> None:
    def app(env: Any, start_response: Any) -> Any:
        write = start_response("200 OK", [])
        write(b"written")
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            start_response("500 Internal Server Error", [], sys.exc_info())
        return [b""]

    exchange, body = run(FartherShoreMiddleware(app, client=platform.client()), environ(platform))
    assert exchange.starts == 2
    assert exchange.exc_info is not None and exchange.exc_info[0] is RuntimeError
    assert body == b"written"


class Tracked:
    def __init__(self) -> None:
        self.closed = 0

    def __iter__(self) -> Any:
        yield b"a"
        yield b"b"

    def close(self) -> None:
        self.closed += 1


def test_the_meter_is_settled_once_when_the_body_is_closed(platform: Platform) -> None:
    client = platform.client()
    tracked = Tracked()

    def app(env: Any, start_response: Any) -> Any:
        get_context(env).meter_stream().add(Usage(meter="tokens", values={"output_tokens": 3}))
        start_response("200 OK", [])
        return tracked

    result = FartherShoreMiddleware(app, client)(
        environ(platform, caller=CALLER), Exchange().start_response
    )
    iterator = iter(result)
    assert next(iterator) == b"a"
    result.close()
    result.close()
    assert tracked.closed == 1
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 3}}]


def test_the_meter_is_settled_when_the_server_drops_the_body_without_closing_it(
    platform: Platform,
) -> None:
    client = platform.client()

    def app(env: Any, start_response: Any) -> Any:
        get_context(env).meter_stream().add(Usage(meter="tokens", values={"output_tokens": 2}))
        start_response("200 OK", [])
        return Tracked()

    result = FartherShoreMiddleware(app, client)(
        environ(platform, caller=CALLER), Exchange().start_response
    )
    iterator = iter(result)
    next(iterator)
    del iterator, result
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 2}}]


def test_an_app_that_fails_still_settles_its_meter(platform: Platform) -> None:
    client = platform.client()

    def app(env: Any, start_response: Any) -> Any:
        get_context(env).meter_stream().add(Usage(meter="tokens", values={"output_tokens": 1}))
        start_response("200 OK", [])
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        run(FartherShoreMiddleware(app, client), environ(platform, caller=CALLER))
    assert client.close() is True
    assert len(platform.reports) == 1


def test_an_app_that_refuses_before_responding_still_settles_its_meter(
    platform: Platform,
) -> None:
    client = platform.client()

    def app(env: Any, start_response: Any) -> Any:
        get_context(env).meter_stream().add(Usage(meter="tokens", values={"output_tokens": 4}))
        raise FartherShoreError(ErrorCode.PERMISSION_DENIED, "no")

    exchange, _ = run(FartherShoreMiddleware(app, client), environ(platform, caller=CALLER))
    assert exchange.code == 403
    assert client.close() is True
    assert [report.usage for report in platform.reports] == [{"tokens": {"output_tokens": 4}}]


def test_already_verified_requests_pass_through(platform: Platform) -> None:
    middleware = FartherShoreMiddleware(ok, platform.client())
    nested = FartherShoreMiddleware(middleware, platform.client())
    exchange, body = run(nested, environ(platform))
    assert (exchange.code, body) == (200, b"ok")


def test_webhooks_are_answered_by_the_middleware(platform: Platform) -> None:
    client = platform.client()
    received: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(lambda event: received.append(event.id))
    reached: list[str] = []

    def app(env: Any, start_response: Any) -> Any:
        reached.append(env["PATH_INFO"])
        return ok(env, start_response)

    middleware = FartherShoreMiddleware(app, client)
    delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
    env = environ(
        platform,
        "POST",
        "/_fs/webhooks",
        body=delivery.body,
        signed=False,
        extra=dict(delivery.headers),
    )
    exchange, body = run(middleware, env)
    assert (exchange.code, json.loads(body)["kind"]) == (200, "handled")
    assert received == [delivery.id]

    exchange, body = run(middleware, environ(platform, "GET", "/_fs/webhooks", signed=False))
    assert (exchange.code, json.loads(body)) == (405, {"error": ErrorCode.METHOD_NOT_ALLOWED})
    assert exchange.header_map()["Allow"] == "POST"

    big = environ(platform, "POST", "/_fs/webhooks", body=b"x" * (1024 * 1024 + 1), signed=False)
    exchange, body = run(middleware, big)
    assert (exchange.code, json.loads(body)) == (413, {"error": ErrorCode.PAYLOAD_TOO_LARGE})
    assert big["wsgi.input"].tell() == 0
    assert reached == []
