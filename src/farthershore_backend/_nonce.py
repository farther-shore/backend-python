from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from . import _wire

_DEFAULT_MAX_ENTRIES = 250_000
# A signature is accepted from one replay window before its timestamp to one
# after it, so an id must be remembered for both windows.
_DEFAULT_TTL = float(2 * _wire.REPLAY_WINDOW_SECONDS + _wire.CLOCK_SKEW_SECONDS)


@runtime_checkable
class NonceStore(Protocol):
    """Remembers accepted request ids so a replayed request is refused.

    The default store is in memory, so replay protection covers one process.
    To cover several replicas, pass a shared store to :class:`Client`, for
    example one backed by Redis ``SET NX`` with an expiry.
    """

    def check_and_remember(self, request_id: str) -> bool:
        """Return whether the id was already seen, and remember it if not.

        An id must be remembered for at least 605 seconds: a signed request
        is accepted for five minutes either side of its timestamp. An exception
        refuses the request: a store that cannot answer never lets a request
        through.
        """
        ...


@runtime_checkable
class AsyncNonceStore(Protocol):
    """A :class:`NonceStore` whose check is a coroutine.

    Use one with the ASGI middleware when the store does network I/O.
    """

    async def check_and_remember(self, request_id: str) -> bool:
        """Return whether the id was already seen, and remember it if not."""
        ...


class MemoryNonceStore:
    """The default, in-process :class:`NonceStore`.

    Holds up to 250,000 ids, each for as long as its signature can be
    accepted. When it is full of unexpired ids it reports every new id as
    seen, refusing requests rather than forgetting ones it must still reject.
    """

    def __init__(
        self,
        *,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        ttl_seconds: float = _DEFAULT_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max_entries
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}
        self._order: deque[tuple[str, float]] = deque()

    def check_and_remember(self, request_id: str) -> bool:
        """Return whether the id was already seen, and remember it if not."""
        with self._lock:
            now = self._clock()
            previous = self._seen.get(request_id)
            if previous is not None:
                if now - previous < self._ttl:
                    return True
                del self._seen[request_id]
            while self._order and now - self._order[0][1] >= self._ttl:
                expired_id, expired_at = self._order.popleft()
                # An id that expired and was accepted again has a newer entry
                # later in the queue; only the matching entry owns the id.
                if self._seen.get(expired_id) == expired_at:
                    del self._seen[expired_id]
            if len(self._seen) >= self._max_entries:
                return True
            self._seen[request_id] = now
            self._order.append((request_id, now))
            return False

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


class RefreshLimiter:
    """Admits at most one configuration refresh per key per window.

    A flood of requests naming unknown routes cannot fan out to the platform.
    """

    def __init__(
        self,
        *,
        window_seconds: float = 30.0,
        max_keys: int = 64,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window_seconds
        self._max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        self._last: OrderedDict[str, float] = OrderedDict()

    def try_acquire(self, key: str) -> bool:
        with self._lock:
            now = self._clock()
            last = self._last.get(key)
            if last is not None and now - last < self._window:
                return False
            self._last[key] = now
            self._last.move_to_end(key)
            while len(self._last) > self._max_keys:
                self._last.popitem(last=False)
            return True
