"""The reference app as Django views, for both WSGI and ASGI."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from django.http import HttpRequest, JsonResponse, StreamingHttpResponse
from django.urls import path
from django.views.decorators.http import require_GET, require_POST

import reference_apps
from farthershore_backend import ErrorCode
from farthershore_backend import require_principal as _require_principal
from farthershore_backend.django import get_context
from reference_apps import CALL, keep_alive, platform_headers, tokens


class ReadsHeadersFirst:
    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> Any:
        request.headers.get("x-fs-signature-v2")
        return self.get_response(request)


def require_principal(request: HttpRequest, permission: str | None = None) -> Any:
    return _require_principal(get_context(request), permission=permission)


def visible_headers(request: HttpRequest) -> list[str]:
    names = list(request.headers) + list(request.META)
    for name, _ in getattr(request, "scope", {}).get("headers", ()):
        if isinstance(name, bytes):
            name = name.decode()
        names.append(name)
    return names


@require_POST
def echo(request: HttpRequest) -> JsonResponse:
    verified = require_principal(request)
    reference_apps.django_ran()
    try:
        body = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": ErrorCode.INVALID_JSON}, status=400)
    verified.report(CALL)
    assert get_context(request) is verified
    return JsonResponse(
        {
            "body": body,
            "org": verified.principal.org_id,
            "platformHeaders": platform_headers(visible_headers(request)),
            "query": request.META["QUERY_STRING"],
        }
    )


@require_POST
def admin(request: HttpRequest) -> JsonResponse:
    require_principal(request, permission="admin:write")
    reference_apps.django_ran()
    return JsonResponse({"ok": True})


@require_POST
def upload(request: HttpRequest) -> JsonResponse:
    require_principal(request)
    reference_apps.django_ran()
    total = 0
    while chunk := request.read(65536):
        total += len(chunk)
    return JsonResponse({"bytes": total})


@require_GET
def stream(request: HttpRequest) -> StreamingHttpResponse:
    verified = require_principal(request)
    reference_apps.django_ran()
    meter = verified.meter_stream()

    def body() -> Any:
        for chunk in (b"a", b"b", b"c"):
            meter.add(tokens(2))
            yield chunk
        meter.end()

    async def body_async() -> Any:
        for chunk in (b"a", b"b", b"c"):
            meter.add(tokens(2))
            yield chunk
        await meter.end_async()

    if hasattr(request, "scope"):
        return StreamingHttpResponse(body_async(), content_type="text/plain")
    return StreamingHttpResponse(body(), content_type="text/plain")


@require_GET
def stream_forever(request: HttpRequest) -> StreamingHttpResponse:
    verified = require_principal(request)
    reference_apps.django_ran()
    verified.meter_stream().add(tokens(5))

    def body() -> Any:
        yield b"x"
        yield from keep_alive()

    async def body_async() -> Any:
        yield b"x"
        await asyncio.Event().wait()

    if hasattr(request, "scope"):
        return StreamingHttpResponse(body_async(), content_type="text/plain")
    return StreamingHttpResponse(body(), content_type="text/plain")


urlpatterns = [
    path("v1/echo", echo),
    path("v1/admin", admin),
    path("v1/upload", upload),
    path("v1/stream", stream),
    path("v1/stream-forever", stream_forever),
]
