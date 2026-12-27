"""The path a backend is served under, which the gateway does not sign.

The gateway signs the path the customer called, and sends the request to the
backend's origin joined with that path. A backend whose origin has a path of its
own receives a longer path than the one signed, unless its host removes the
prefix on the way.
"""

from __future__ import annotations

import re

from ._errors import ConfigurationError

# Whole segments of printable ASCII, with no trailing slash, query, fragment or
# dot segment.
_BASE_PATH = re.compile(r"(?:/(?!\.{1,2}(?:/|\Z))(?:(?![/?#])[!-~])+)+")


def check_base_path(value: object) -> str:
    """Read a client's ``base_path`` setting."""
    if value is None:
        return ""
    if not isinstance(value, str) or _BASE_PATH.fullmatch(value) is None:
        raise ConfigurationError(
            "base_path must be the path of this backend's origin, such as /api: "
            "it starts with a slash, does not end with one, and is written percent-encoded "
            "as in the URL"
        )
    return value


def without_base_path(base_path: str, path: str) -> str:
    """Return the path without the base path. One that lacks it is unchanged."""
    if not base_path:
        return path
    if path == base_path:
        return "/"
    if path.startswith(base_path + "/"):
        return path[len(base_path) :]
    return path
