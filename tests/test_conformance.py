"""Every case in adapter-conformance.json, against each framework on a real server."""

from __future__ import annotations

import contextlib
import http.client
import json
import select
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import pytest

import reference_apps
import servers
from conftest import load
from farthershore_backend.testing import Caller, FakePlatform, member

SUITE = load("adapter-conformance.json")
CALLER = member(SUITE["caller"]["org"], SUITE["caller"]["subject"], *SUITE["caller"]["permissions"])


@dataclass(frozen=True)
class Target:
    name: str
    build: Callable[..., Any]
    server: type[servers.Server]
    # The status the framework itself answers a malformed JSON body with,
    # when it parses the body before the handler runs.
    malformed_json_status: int | None = None


TARGETS = [
    Target("asgi-uvicorn", reference_apps.asgi_app, servers.Uvicorn),
    Target("starlette-uvicorn", reference_apps.starlette_app, servers.Uvicorn),
    Target("fastapi-uvicorn", reference_apps.fastapi_app, servers.Uvicorn, 422),
    Target("django-asgi-uvicorn", reference_apps.django_asgi_app, servers.Uvicorn),
    Target("litestar-uvicorn", reference_apps.litestar_app, servers.Uvicorn),
    Target("quart-uvicorn", reference_apps.quart_app, servers.Uvicorn),
    Target("quart-hypercorn", reference_apps.quart_app, servers.Hypercorn),
    Target("asgi-hypercorn", reference_apps.asgi_app, servers.Hypercorn),
    Target("starlette-hypercorn", reference_apps.starlette_app, servers.Hypercorn),
    Target("fastapi-hypercorn", reference_apps.fastapi_app, servers.Hypercorn, 422),
    Target("wsgi-werkzeug", reference_apps.wsgi_app, servers.Werkzeug),
    Target("wsgi-waitress", reference_apps.wsgi_app, servers.Waitress),
    Target("wsgi-wsgiref", reference_apps.wsgi_app, servers.Wsgiref),
    Target("flask-werkzeug", reference_apps.flask_app, servers.Werkzeug),
    Target("flask-waitress", reference_apps.flask_app, servers.Waitress),
    # Django's own development server is built on wsgiref.
    Target("django-wsgi-wsgiref", reference_apps.django_wsgi_app, servers.Wsgiref),
    Target("django-wsgi-waitress", reference_apps.django_wsgi_app, servers.Waitress),
]


def test_the_suite_is_the_shared_one() -> None:
    assert SUITE["version"] == 1
    assert len(SUITE["cases"]) == 14


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes


def send(
    url: str, method: str, target: str, headers: dict[str, str], body: bytes, *, disconnect: bool
) -> Answer:
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
    try:
        connection.putrequest(method, target, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        if body or method == "POST":
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders()
        raw_socket = connection.sock

        # A server may answer a large upload before reading it and then close
        # the connection. Like any careful client, wait briefly for such an
        # early answer before sending the body, so it is not lost to a reset.
        early = len(body) > 1024 * 1024 and select.select([raw_socket], [], [], 0.5)[0]
        if not early:
            with contextlib.suppress(OSError):
                connection.send(body)
        response = connection.getresponse()
        found = {name.lower(): value for name, value in response.getheaders()}
        if disconnect:
            assert response.read(1) != b""
            raw_socket.shutdown(socket.SHUT_RDWR)
            response.close()
            return Answer(response.status, found, b"")
        return Answer(response.status, found, response.read())
    finally:
        connection.close()


@pytest.mark.parametrize("case", SUITE["cases"], ids=lambda case: case["id"])
@pytest.mark.parametrize("target", TARGETS, ids=lambda target: target.name)
def test_conformance(target: Target, case: dict[str, Any]) -> None:
    request, expect = case["request"], case["expect"]
    platform = FakePlatform()
    fs = platform.client()
    runs: list[int] = []
    server = target.server(target.build(fs, lambda: runs.append(1)))
    closed = False

    def close() -> None:
        nonlocal closed
        if not closed:
            closed = True
            server.close()

    try:
        body = request.get("body", "").encode()
        if "bodyBytes" in request:
            body = b"a" * request["bodyBytes"]
        path = request["path"]
        if request.get("query"):
            path += f"?{request['query']}"
        headers: dict[str, str] = {}
        if "contentType" in request:
            headers["Content-Type"] = request["contentType"]
        signing = request["signing"]
        caller: Caller | None = CALLER
        if signing == "valid-no-caller":
            caller = None
        # Another key's id: the request is genuine, but not for this backend.
        key_ids = None
        if signing == "valid-other-key":
            key_ids = ["0" * 64]
        # Well-formed headers the signature does not cover.
        sent_as = None
        if signing == "bad-signature":
            sent_as = "another-request"
        signed_body = None
        if "signedBody" in request:
            signed_body = request["signedBody"].encode()
        if signing != "none":
            headers.update(
                platform.sign(
                    request["method"],
                    path,
                    body=body,
                    content_type=request.get("contentType"),
                    caller=caller,
                    signed_body=signed_body,
                    key_ids=key_ids,
                    sent_as=sent_as,
                )
            )
        disconnect = request.get("disconnectAfterFirstChunk", False)
        if request.get("sendTwice"):
            first = send(server.url, request["method"], path, headers, body, disconnect=False)
            assert first.status == 200
            runs.clear()
        answer = send(server.url, request["method"], path, headers, body, disconnect=disconnect)

        expected_status = expect["status"]
        handler_parses = True
        if case["id"] == "malformed-json":
            handler_parses = target.malformed_json_status is None
            expected_status = target.malformed_json_status or expected_status
        assert answer.status == expected_status, answer.body
        if "json" in expect:
            assert json.loads(answer.body) == expect["json"]
        if "text" in expect:
            assert answer.body.decode() == expect["text"]
        if expect.get("handlerRuns") is False and not (
            case["id"] == "malformed-json" and handler_parses
        ):
            assert runs == [], "the handler ran for a refused request"

        expected_usage = expect.get("usageReportedOnce")
        if disconnect:
            deadline = time.monotonic() + 10
            while not platform.reports and time.monotonic() < deadline:
                time.sleep(0.01)
        close()
        assert fs.close(timeout=15) is True
        in_headers = platform.header_usage(answer.headers)
        reports = platform.reports
        if expected_usage is None:
            assert in_headers is None and reports == []
        elif in_headers is not None:
            assert reports == [], "usage was reported on both lanes"
            assert in_headers == expected_usage
        else:
            assert expect.get("usageLane") != "response-headers", (
                "usage was delivered after the response; want it on the response headers"
            )
            assert [report.usage for report in reports] == [expected_usage]
    finally:
        close()
        fs.close(timeout=5)
