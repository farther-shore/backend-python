"""How a :class:`~farthershore_backend.testing.FakePlatform` answers and reads usage."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from . import _names
from ._http import HTTPResponse


def usage_of(measurements: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Sum measurements per meter and measure, as the platform does."""
    usage: dict[str, dict[str, int]] = {}
    for measurement in measurements:
        values = usage.setdefault(measurement["meter"], {})
        for measure, value in measurement["values"].items():
            values[measure] = values.get(measure, 0) + value
    return usage


def error(code: str, message: str) -> dict[str, Any]:
    """Return the body of an error the platform answers with."""
    return {"error": {"code": code, "message": message}}


def reply(status: int, body: Mapping[str, Any]) -> HTTPResponse:
    """Return a JSON answer of the platform."""
    return HTTPResponse(
        status=status,
        headers={_names.LOWER_CONTENT_TYPE: _names.JSON},
        body=json.dumps(body).encode(),
    )
