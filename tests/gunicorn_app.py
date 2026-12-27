"""The WSGI reference app for a server started in another process.

The signing key comes from the environment, so the test process can sign
requests this process verifies, and usage delivered after a response is
appended to a file the test reads.
"""

from __future__ import annotations

import os
from typing import Any

import reference_apps
from farthershore_backend import HTTPRequest, HTTPResponse
from farthershore_backend.testing import FakePlatform

platform = FakePlatform(signing_seed=bytes.fromhex(os.environ["FS_TEST_SEED"]))


def transport(request: HTTPRequest) -> HTTPResponse:
    response = platform.transport(request)
    if request.url.endswith("/_fs/usage/reports") and response.status == 202:
        with open(os.environ["FS_TEST_REPORTS"], "ab") as reports:
            reports.write((request.body or b"") + b"\n")
    return response


_client = platform.client(http_client=transport)
_wsgi = reference_apps.wsgi_app(_client, lambda: None)
_django = reference_apps.django_wsgi_app(_client, lambda: None)
_DJANGO = "/django"


def app(environ: Any, start_response: Any) -> Any:
    """Serve the plain WSGI app, and the Django one under ``/django``."""
    if environ["PATH_INFO"].startswith(_DJANGO):
        environ["PATH_INFO"] = environ["PATH_INFO"][len(_DJANGO) :]
        environ["RAW_URI"] = environ["RAW_URI"][len(_DJANGO) :]
        return _django(environ, start_response)
    return _wsgi(environ, start_response)
