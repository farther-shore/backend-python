"""What analytics can store of the properties a builder passes.

A measurement and a tracked event both describe themselves with properties.
Neither ever fails over one: what cannot be stored is left out and named, so
the caller can warn about it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

MAX_PROPERTY_BYTES = 64
"""The longest property text, in UTF-8 bytes."""

WHOLE = "properties"
"""What is named as left out when the properties are not a mapping at all."""

_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NUMBER_KINDS = frozenset("biuf")
"""NumPy's kinds of boolean, integer, unsigned integer and float."""


def keep_storable(
    given: object, limit: int, storable: Callable[[object], bool]
) -> tuple[dict[str, Any], list[str]]:
    """Return up to ``limit`` properties that can be stored, and the names of the rest.

    Both are in name order, by UTF-16 code unit as every backend SDK orders
    them: the order decides which properties are kept when there are too many.
    """
    if given is None:
        return {}, []
    if not isinstance(given, Mapping):
        return {}, [WHOLE]
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for name in sorted(given, key=_code_units):
        value = _plain(given[name])
        if (
            len(kept) < limit
            and isinstance(name, str)
            and _NAME.fullmatch(name)
            and storable(value)
        ):
            kept[name] = value
        else:
            dropped.append(str(name))
    return kept, dropped


def _plain(value: object) -> object:
    """The Python value a NumPy number or boolean holds; anything else as it is.

    A NumPy date or duration can hold a bare integer too, so its kind decides.
    """
    try:
        if value.dtype.kind in _NUMBER_KINDS:  # type: ignore[attr-defined]
            return value.item()  # type: ignore[attr-defined]
    except Exception:
        return value
    return value


def _code_units(name: object) -> bytes:
    return str(name).encode("utf-16-be", "surrogatepass")


def storable_text(value: object) -> bool:
    """Whether a value is a bool, or text of 1 to 64 bytes with no control character."""
    if isinstance(value, bool):
        return True
    if not isinstance(value, str) or not value or _CONTROL.search(value):
        return False
    try:
        return len(value.encode()) <= MAX_PROPERTY_BYTES
    except UnicodeEncodeError:
        return False


def storable_number(value: object) -> bool:
    """Whether a value is a number JSON can carry: an int or float that is finite."""
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False
