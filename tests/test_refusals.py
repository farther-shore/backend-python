"""Every way a request is refused, sent to each framework on a real server."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

import pytest

import reference_apps
import servers
from conftest import CALLER, Platform
from farthershore_backend import WebhookEventType, WebhookRejection
from test_conformance import Answer, send

APPS = [
    ("asgi", reference_apps.asgi_app, servers.Uvicorn),
    ("starlette", reference_apps.starlette_app, servers.Uvicorn),
    ("fastapi", reference_apps.fastapi_app, servers.Uvicorn),
    ("django-asgi", reference_apps.django_asgi_app, servers.Uvicorn),
    ("wsgi", reference_apps.wsgi_app, servers.Wsgiref),
    ("flask", reference_apps.flask_app, servers.Werkzeug),
    ("django-wsgi", reference_apps.django_wsgi_app, servers.Wsgiref),
]
PATH = "/v1/echo"
BODY = b'{"q":1}'
WEEK = 7 * 86_400


class Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno == logging.WARNING:
            self.messages.append(record.getMessage())


def rows(platform: Platform) -> list[tuple[dict[str, str], int, dict[str, str]]]:
    """Return each refused request's headers, its status and its body."""

    def sign(**options: Any) -> dict[str, str]:
        return platform.sign(
            "POST", PATH, body=BODY, content_type="application/json", caller=CALLER, **options
        )

    def changed(name: str, value: str | None) -> dict[str, str]:
        headers = {**sign(), name: value or ""}
        if value is None:
            del headers[name]
        return headers

    def current(headers: dict[str, str]) -> dict[str, str]:
        """Keep the certificate current, so only the request itself is late."""
        return {**headers, "x-fs-certificate": sign()["x-fs-certificate"]}

    forger = Platform()
    forger.secret_key = platform.secret_key
    forged = forger.sign("POST", PATH, body=BODY, content_type="application/json", caller=CALLER)
    old = sign(at=time.time() - WEEK)["x-fs-certificate"]
    return [
        (changed("x-fs-signature-v2", None), 401, {"error": "missing_signature"}),
        (changed("x-fs-certificate", None), 401, {"error": "malformed_signature"}),
        (changed("x-fs-key-ids", "junk"), 401, {"error": "malformed_signature"}),
        (
            changed("x-fs-certificate", "junk"),
            401,
            {"error": "bad_signature", "reason": "certificate_invalid"},
        ),
        (forged, 401, {"error": "bad_signature", "reason": "certificate_invalid"}),
        (
            changed("x-fs-certificate", old),
            401,
            {"error": "expired_signature", "reason": "certificate_expired"},
        ),
        (changed("x-fs-signature-v2", "A" * 86), 401, {"error": "bad_signature"}),
        (current(sign(at=time.time() - 120)), 401, {"error": "expired_signature"}),
        (sign(signed_body=b"other"), 401, {"error": "body_hash_mismatch"}),
        (
            sign(key_ids=["0" * 64]),
            401,
            {"error": "unknown_key_id", "reason": "key_not_authorized"},
        ),
        (changed("x-fs-business-id", "biz_other"), 401, {"error": "route_mismatch"}),
        (sign(backend_id="be_other"), 401, {"error": "route_mismatch"}),
        (sign(environment=platform.preview("pr-1")), 401, {"error": "environment_mismatch"}),
        (sign(environment_epoch=2), 401, {"error": "environment_mismatch"}),
        (sign(route_id="route_new"), 403, {"error": "route_unknown", "routeId": "route_new"}),
    ]


@pytest.mark.parametrize(("name", "build", "server"), APPS, ids=[name for name, *_ in APPS])
def test_every_refusal_is_answered_and_logged_once(
    name: str, build: Callable[..., Any], server: Any
) -> None:
    platform = Platform()
    records = Records()
    logger = logging.Logger(name)
    logger.addHandler(records)
    fs = platform.client(backend="backend", environment="production", logger=logger)
    rejections: list[WebhookRejection] = []
    fs.on_rejected(rejections.append)
    runs: list[int] = []
    running = server(build(fs, lambda: runs.append(1)))

    def post(path: str, headers: dict[str, str], body: bytes) -> Answer:
        return send(running.url, "POST", path, headers, body, disconnect=False)

    typed = {"Content-Type": "application/json"}
    try:
        for headers, status, body in rows(platform):
            records.messages.clear()
            answer = post(PATH, {**typed, **headers}, BODY)
            assert (answer.status, json.loads(answer.body)) == (status, body)
            (line,) = [line for line in records.messages if line.startswith("request rejected")]
            code = body["error"]
            if "reason" in body:
                code = f"{code}, {body['reason']}"
            assert line.startswith(f"request rejected ({code}): ")
            # Never a header, the secret key or a body.
            assert not any(value in line for value in headers.values() if len(value) > 20)
            assert platform.secret_key not in line
        assert runs == []

        genuine = platform.sign(
            "POST", PATH, body=BODY, content_type="application/json", caller=CALLER
        )
        assert post(PATH, {**typed, **genuine}, BODY).status == 200
        records.messages.clear()
        replayed = post(PATH, {**typed, **genuine}, BODY)
        assert json.loads(replayed.body) == {"error": "replayed_nonce"}
        assert len(records.messages) == 1
        assert len(runs) == 1

        delivery = platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, {})
        assert post("/_fs/webhooks", dict(delivery.headers), delivery.body).status == 200
        assert rejections == []
        tampered = post("/_fs/webhooks", dict(delivery.headers), delivery.body + b" ")
        assert tampered.status == 401
        oversized = post("/_fs/webhooks", dict(delivery.headers), b"a" * (1024 * 1024 + 1))
        assert json.loads(oversized.body) == {"error": "payload_too_large"}
        assert [rejection.reason for rejection in rejections] == [
            "no_matching_signature",
            "payload_too_large",
        ]
    finally:
        running.close()
        fs.close(timeout=5)


def test_a_logger_that_fails_does_not_change_the_answer(platform: Platform) -> None:
    from farthershore_backend.asgi import FartherShoreMiddleware
    from test_asgi import Exchange, ok, run, scope

    class Broken(logging.Logger):
        def warning(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("the log is full")

    client = platform.client(logger=Broken("broken"))
    request = scope(platform)
    request["headers"] = []
    exchange = run(FartherShoreMiddleware(ok, client), request, Exchange())
    assert (exchange.status, exchange.json) == (401, {"error": "missing_signature"})
