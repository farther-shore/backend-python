"""The base of the SDK's fixed sets of values."""

from __future__ import annotations

import enum


class Value(str, enum.Enum):
    """One of a fixed set of values.

    It equals, hashes, prints and serializes as its wire string, so it can be
    compared with, looked up by, logged and sent as that string.
    """

    def __str__(self) -> str:
        return str(self.value)
