"""Django and Django REST Framework views for the framework-rule tests."""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest, JsonResponse
from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

from farthershore_backend.django import get_context, requires
from farthershore_backend.drf import FartherShoreAuthentication
from farthershore_backend.drf import requires as drf_requires
from reference_apps import CALL


class ReadsBodyFirst:
    """A middleware that reads the request stream before the SDK sees it."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> Any:
        request.read()
        return self.get_response(request)


def echo(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"ok": True})


def boom(request: HttpRequest) -> JsonResponse:
    context = get_context(request)
    assert context is not None
    context.track("import.failed", {"reason": "timeout"})
    context.report(CALL)
    raise RuntimeError("the view failed")


async def boom_async(request: HttpRequest) -> JsonResponse:
    context = get_context(request)
    assert context is not None
    await context.track_async("import.failed", {"reason": "timeout"})
    context.report(CALL)
    raise RuntimeError("the view failed")


@requires("admin:write")
def guarded(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"ok": True})


@requires("reports:read")
async def guarded_async(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"ok": True})


class Widgets(APIView):
    authentication_classes = (FartherShoreAuthentication,)
    permission_classes = (drf_requires("reports:read"),)

    def get(self, request: Any) -> Response:
        return Response(
            {
                "org": request.auth.principal.org_id,
                "user": request.user.principal.subject.member_id,
                "authenticated": request.user.is_authenticated,
            }
        )


class Admin(APIView):
    authentication_classes = (FartherShoreAuthentication,)
    permission_classes = (drf_requires("admin:write"),)

    def get(self, request: Any) -> Response:
        return Response({"ok": True})


class AnyCaller(APIView):
    authentication_classes = (FartherShoreAuthentication,)
    permission_classes = (drf_requires(),)

    def get(self, request: Any) -> Response:
        return Response({"ok": True})


class Open(APIView):
    authentication_classes = (FartherShoreAuthentication,)
    permission_classes = ()

    def get(self, request: Any) -> Response:
        return Response({"auth": request.auth is None})


urlpatterns = [
    path("boom", boom),
    path("echo", echo),
    path("boom-async", boom_async),
    path("guarded", guarded),
    path("guarded-async", guarded_async),
    path("drf/widgets", Widgets.as_view()),
    path("drf/admin", Admin.as_view()),
    path("drf/any", AnyCaller.as_view()),
    path("drf/open", Open.as_view()),
]
