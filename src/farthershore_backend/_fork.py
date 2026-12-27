"""Renewing locks in a forked worker process."""

from __future__ import annotations

import os
import weakref
from typing import Protocol


class Renewable(Protocol):
    """Something whose locks and running threads do not survive a fork."""

    def renew(self) -> None:
        """Replace them. It runs in the child, before any other thread starts."""


_live: weakref.WeakSet[Renewable] = weakref.WeakSet()


def renew_after_fork(owner: Renewable) -> None:
    """Call ``owner.renew()`` in every process forked from this one."""
    _live.add(owner)


def _renew_all() -> None:
    for owner in list(_live):
        owner.renew()


# A thread of the parent may hold a lock at the moment of the fork, and is not
# there in the child to release it.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_renew_all)
