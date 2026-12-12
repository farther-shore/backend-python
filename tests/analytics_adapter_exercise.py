"""Exercise analytics assertions through all seven real framework adapters."""

import asyncio
from collections.abc import Callable
from typing import Any

import reference_apps
from conftest import CALLER
from farthershore_backend import Client
from farthershore_backend.testing import FakePlatform
from test_frameworks import BODY, django_headers, signed

FRAMEWORKS = ("asgi", "wsgi", "starlette", "fastapi", "flask", "django", "django_async")


def exercise_adapter(
    framework: str,
    platform: FakePlatform,
    fs: Client,
    check_response: Callable[[Any, str], None],
) -> None:
    if framework == "asgi":
        from test_asgi import Exchange, body_messages, scope

        exchange = Exchange(body_messages(BODY))
        app = reference_apps.asgi_app(fs, lambda: None)
        asyncio.run(app(scope(platform, body=BODY, caller=CALLER), exchange.receive, exchange.send))
        assert exchange.status == 200
        check_response(exchange.headers, platform.secret_key)
    elif framework == "wsgi":
        from test_wsgi import environ, run

        app = reference_apps.wsgi_app(fs, lambda: None)
        exchange, _ = run(app, environ(platform, body=BODY, caller=CALLER))
        assert exchange.code == 200
        check_response(exchange.header_map(), platform.secret_key)
    elif framework in {"starlette", "fastapi"}:
        from starlette.testclient import TestClient

        app = getattr(reference_apps, framework + "_app")(fs, lambda: None)
        with TestClient(app) as client:
            response = client.post(
                "/v1/echo", content=BODY, headers=signed(platform, "POST", "/v1/echo", BODY)
            )
            assert response.status_code == 200
            check_response(response.headers, platform.secret_key)
    elif framework == "flask":
        app = reference_apps.flask_app(fs, lambda: None)
        response = app.test_client().post(
            "/v1/echo", data=BODY, headers=signed(platform, "POST", "/v1/echo", BODY)
        )
        assert response.status_code == 200
        check_response(response.headers, platform.secret_key)
    else:
        from django.test import AsyncClient, Client

        reference_apps._django_setup(fs, lambda: None)
        options = {
            "data": BODY,
            "content_type": "application/json",
            "headers": django_headers(signed(platform, "POST", "/v1/echo", BODY)),
        }
        if framework == "django":
            response = Client().post("/v1/echo", **options)
        else:
            response = asyncio.run(AsyncClient().post("/v1/echo", **options))
        assert response.status_code == 200
        check_response(response.headers, platform.secret_key)
    if framework == "flask":
        response.close()
