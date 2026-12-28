"""Shared domain-separated product analytics identifiers."""

from __future__ import annotations

import hashlib
import json
import math
import secrets as secrets
import time
from decimal import Decimal
from typing import Any

from . import _vocabulary as v


def compact(value: Any, *, ascii_only: bool = False) -> str:
    """Serialize compact ECMAScript-compatible Unicode JSON strings."""
    if ascii_only:
        return _ascii_json(compact(value))
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > 2**53 - 1:
        value = float(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Use finite JSON numbers.")
        if value == 0:
            return "0"
        # The number itself: a subclass such as NumPy's prints its own name around it.
        text = float.__repr__(value)
        if 1e-6 <= abs(value) < 1e21:
            return _fixed_number(text)
        mantissa, _, exponent = text.partition("e")
        if exponent:
            sign = "+"
            if int(exponent) < 0:
                sign = "-"
            return mantissa.removesuffix(".0") + "e" + sign + str(abs(int(exponent)))
        return text
    if isinstance(value, list):
        return "[" + ",".join(compact(item) for item in value) + "]"
    if isinstance(value, dict):
        return (
            "{" + ",".join(compact(key) + ":" + compact(item) for key, item in value.items()) + "}"
        )
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    # Merge explicit UTF-16 pairs; escape lone surrogates like JSON.stringify.
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _ascii_json(text: str) -> str:
    # Header transport escapes UTF-16 code units, including DEL and lone surrogates.
    units = text.encode("utf-16-be", "surrogatepass")
    escaped = []
    for index in range(0, len(units), 2):
        unit = int.from_bytes(units[index : index + 2], "big")
        if unit <= 126:
            escaped.append(chr(unit))
        else:
            escaped.append(f"\\u{unit:04x}")
    return "".join(escaped)


def _fixed_number(text: str) -> str:
    result = format(Decimal(text), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


def size(value: Any) -> int:
    return len(compact(value).encode("utf-8"))


def chars(value: str) -> int:
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def encode_id(value: int) -> str:
    """Encode a 128-bit value as 26 uppercase Crockford digits."""
    result = ""
    for _ in range(26):
        result = v.PRODUCT_EVENT_BASE32[value & 31] + result
        value >>= 5
    return result


def derive_product_analytics_id(domain: str, name: str, dedupe_key: str) -> str:
    """Hash exact compact JSON in its separate event or cost domain."""
    canonical = domain + compact([name, dedupe_key])
    return encode_id(int.from_bytes(hashlib.sha256(canonical.encode()).digest()[:16], "big"))


class MonotonicIdFactory:
    """Monotonic ULIDs scoped to one request or one signed batch."""

    def __init__(self) -> None:
        self.last_time = -1
        self.random = 0

    def next_id(self) -> str:
        """Create the next ID without allowing clock regression or random overflow."""
        now = max(time.time_ns() // 1_000_000, self.last_time)
        if now == self.last_time:
            self.random += 1
        else:
            self.random = secrets.randbits(80)
        if self.random >= 1 << 80:
            raise OverflowError("ULID exhausted; retry after clock advances.")
        self.last_time = now
        return encode_id((now << 80) | self.random)
