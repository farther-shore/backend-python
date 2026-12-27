"""One call at a time, on a thread of its own, that any number of callers wait for."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Generic, TypeVar

from ._fork import renew_after_fork

T = TypeVar("T")

_THREAD_NAME = "farthershore-load"


class _Call(Generic[T]):
    def __init__(self) -> None:
        self.started_at = time.monotonic()
        self.done = threading.Event()
        self.value: T | None = None
        self.error: BaseException | None = None


class Flight(Generic[T]):
    """Shares one in-progress call between concurrent callers.

    The call has its own thread, so a caller can stop waiting for one that
    nothing else can interrupt, such as a name lookup. The thread ends with the
    call.

    Args:
        work: The call to make.
        keep: Records what the call returned, and returns what callers get. It
            is not run for a call that was given up on, whose answer is too old.
        limit: How many seconds a call may run before the next caller starts
            another in its place.
    """

    def __init__(self, work: Callable[[], T], *, keep: Callable[[T], T], limit: float) -> None:
        self._work = work
        self._keep = keep
        self._limit = limit
        self._lock = threading.Lock()
        self._current: _Call[T] | None = None
        renew_after_fork(self)

    def renew(self) -> None:
        """Forget the call that the parent process was making."""
        self._lock = threading.Lock()
        self._current = None

    def do(self, wait: float, *, unless: Callable[[], T | None]) -> T:
        """Start the call, or join the one in progress, and wait for it.

        ``unless`` returns what to use instead when no call is needed. It is
        asked again here because another caller may have just finished one.

        Raises:
            TimeoutError: The call was still running after ``wait`` seconds.
            RuntimeError: The process cannot start another thread.
        """
        with self._lock:
            settled = unless()
            if settled is not None:
                return settled
            call = self._current
            if call is None or time.monotonic() - call.started_at > self._limit:
                call = _Call()
                threading.Thread(
                    target=self._run, args=(call,), name=_THREAD_NAME, daemon=True
                ).start()
                self._current = call
        if not call.done.wait(wait):
            raise TimeoutError(f"no answer within {wait:g} seconds")
        if call.error is not None:
            raise call.error
        return call.value  # type: ignore[return-value]

    def _run(self, call: _Call[T]) -> None:
        try:
            value = self._work()
            with self._lock:
                if self._current is not call:
                    raise TimeoutError("the answer came too late")
                call.value = self._keep(value)
        except BaseException as error:
            call.error = error
        finally:
            with self._lock:
                if self._current is call:
                    self._current = None
            call.done.set()
