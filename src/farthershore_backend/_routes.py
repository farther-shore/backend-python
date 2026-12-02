"""Comparing the routes an app serves with the routes its business declares."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

# The platform orders routes the way JavaScript's default string comparison
# does, which is not code-point order: punctuation sorts before digits and
# letters, and a letter's case only breaks ties. This is that order for
# printable ASCII.
_ORDER = " _-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$0123456789abcdefghijklmnopqrstuvwxyz"
_RANK = {character: index for index, character in enumerate(_ORDER)}
_PARAMETER = re.compile(r"[<{][^<>{}]+[>}]")
# A parameter that matches the rest of the path, in the platform's form.
_REST = "{__fs_rest}"
# What a path segment is, for the platform's route order.
_GREEDY = "greedy"
_SINGLE = "single"
_PARAM = "param"
_LITERAL = "literal"


@dataclass(frozen=True)
class ReconcileResult:
    """What :meth:`Client.ready` found when it compared the app's routes.

    Attributes:
        in_sync: The app serves exactly the routes the business declares.
        reported_drift: A difference was reported to the platform.
        confirmed_route_ids: Declared routes awaiting confirmation that this
            app was found to serve, and confirmed.
        report_error: Why a report could not be sent, if one could not.
    """

    in_sync: bool
    reported_drift: bool = False
    confirmed_route_ids: tuple[str, ...] = ()
    report_error: str | None = None


def _collation_key(text: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    primary = tuple(_RANK.get(character.lower(), 1000 + ord(character)) for character in text)
    return primary, tuple(character.isupper() for character in text)


def _segment(segment: str) -> str:
    if segment == "**":
        return _REST
    if segment == "*":
        return "{splat}"
    if segment.startswith(":"):
        return "{" + segment[1:] + "}"
    if segment.startswith("[") and segment.endswith("]"):
        return "{" + segment[1:-1] + "}"
    return segment


def normalize_path(path: str) -> str:
    """Write a route path the way the platform does: ``/items/{id}``."""
    if path in ("", "/"):
        return "/"
    joined = "/".join(_segment(part) for part in path.split("/") if part)
    if path.startswith("/"):
        return "/" + joined
    return joined


def path_from_template(template: str, *, flask: bool = False) -> str:
    """Convert a framework's route template to the platform's form.

    ``/items/{id:int}`` (Starlette) and ``/items/<int:id>`` (Flask) both
    become ``/items/{id}``. A parameter that matches the rest of the path
    becomes ``{__fs_rest}``.
    """

    def replace(match: re.Match[str]) -> str:
        whole = match.group(0)
        if flask:
            converter, _, name = whole[1:-1].rpartition(":")
            converter = converter.split("(", 1)[0]
        else:
            name, _, converter = whole[1:-1].partition(":")
        if converter == "path":
            return _REST
        return "{" + name + "}"

    return normalize_path(_PARAMETER.sub(replace, template))


def canonical_routes(routes: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return the served routes as unique, normalized ``(METHOD, path)`` pairs."""
    seen: dict[tuple[str, str], None] = {}
    for method, path in routes:
        upper = method.upper()
        if upper in _METHODS:
            seen.setdefault((upper, normalize_path(path)))
    return list(seen)


def _segment_kind(segment: str) -> str:
    if segment in ("**", _REST):
        return _GREEDY
    if segment == "*":
        return _SINGLE
    if segment.startswith(":"):
        if len(segment) >= 2:
            return _PARAM
        return _LITERAL
    if len(segment) >= 3 and (
        (segment[0] == "{" and segment[-1] == "}") or (segment[0] == "[" and segment[-1] == "]")
    ):
        return _PARAM
    return _LITERAL


def _precedence(route: tuple[str, str]) -> tuple[Any, ...]:
    """Sort key for the platform's route order.

    More literal segments first, then fewer greedy ones, then more segments,
    then an exact method before ``*``, then method and path as text.
    """
    method, path = route
    kinds = [_segment_kind(part) for part in path.split("/") if part]
    return (
        -kinds.count(_LITERAL),
        kinds.count(_GREEDY),
        -len(kinds),
        method == "*",
        _collation_key(method),
        _collation_key(path),
    )


def surface_hash(routes: Iterable[tuple[str, str]]) -> str:
    """Hash a set of routes the way the platform hashes a business's routes."""
    ordered = sorted(routes, key=_precedence)
    canonical = [f"{method.upper()} {path}" for method, path in ordered]
    encoded = json.dumps(canonical, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def reconcile(
    routes: Iterable[tuple[str, str]],
    *,
    backend_id: str,
    surface_hash: str,
    lock_version: int,
    pending: Mapping[tuple[str, str], str],
    confirm: Callable[[dict[str, Any]], None],
    report_drift: Callable[[dict[str, Any]], None],
) -> ReconcileResult:
    """Compare the served routes with the declared ones and report what differs.

    ``pending`` maps a declared route awaiting confirmation to its id. A
    report that cannot be sent is recorded on the result, never raised.
    """
    served = canonical_routes(routes)
    reflected_hash = _surface_hash(served)
    in_sync = reflected_hash == surface_hash
    confirmed = tuple(route_id for key, route_id in pending.items() if key in set(served))
    try:
        if confirmed:
            confirm(
                {
                    "backendId": backend_id,
                    "lockVersion": lock_version,
                    "servedRouteIds": list(confirmed),
                }
            )
        if not in_sync:
            report_drift(
                {
                    "backendId": backend_id,
                    "lockVersion": lock_version,
                    "reflectedSurfaceHash": reflected_hash,
                    "routes": [{"method": method, "path": path} for method, path in served],
                }
            )
    except Exception as error:
        return ReconcileResult(in_sync=in_sync, report_error=str(error))
    return ReconcileResult(
        in_sync=in_sync, reported_drift=not in_sync, confirmed_route_ids=confirmed
    )


_surface_hash = surface_hash
