"""The WSGI reference app for a server started in another process.

The signing key comes from the environment, so the test process can sign
requests this process verifies, and usage delivered after a response is
appended to a file the test reads.
"""

from __future__ import annotations

import os

import reference_apps
from farthershore_backend import HTTPRequest, HTTPResponse
from farthershore_backend.testing import FakePlatform

platform = FakePlatform(signing_seed=bytes.fromhex(os.environ["FS_TEST_SEED"]))


def transport(request: HTTPRequest) -> HTTPResponse:
    response = platform.transport(request)
    if request.url.endswith("/v1/metering/events") and response.status == 202:
        with open(os.environ["FS_TEST_REPORTS"], "ab") as reports:
            reports.write((request.body or b"") + b"\n")
    return response


app = reference_apps.wsgi_app(platform.client(http_client=transport), lambda: None)
