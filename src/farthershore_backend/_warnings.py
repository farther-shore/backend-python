"""Isolation boundary for builder warning code."""

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import local

_pending = local()
_MAX_NAME_CHARS = 64
# What JSON leaves as it is and a log would still break a line on or fail to write.
_UNPRINTED = re.compile("[\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def quoted(name: object) -> str:
    """Return a name a builder supplied, for a warning.

    It is in double quotes, on one line, and cut to its first 64 characters.
    """
    text = str(name)
    if len(text) > _MAX_NAME_CHARS:
        text = f"{text[:_MAX_NAME_CHARS]}…"
    return _UNPRINTED.sub(_escaped, json.dumps(text, ensure_ascii=False))


def _escaped(character: re.Match[str]) -> str:
    return f"\\u{ord(character[0]):04x}"


def _safe_warn(sink: Callable[..., None] | None, message: str, *args: object) -> None:
    # Warn only after custody and outcomes settle; builder code cannot change them.
    if sink is None:
        return
    if args:
        original = sink

        def formatted(text: str) -> None:
            original(text, *args)

        sink = formatted
    queue = getattr(_pending, "queue", None)
    if queue is not None:
        queue.append((sink, message))
        return
    try:  # noqa: SIM105 - the warning boundary is deliberately explicit.
        sink(message)
    except Exception:  # noqa: S110 - warning failures must remain silent.
        pass


@contextmanager
def _defer_warnings() -> Iterator[list[tuple[Callable[[str], None], str]]]:
    """Collect warning intents until the owner settles its outcome."""
    previous = getattr(_pending, "queue", None)
    queue: list[tuple[Callable[[str], None], str]] = []
    _pending.queue = queue
    try:
        yield queue
    finally:
        _pending.queue = previous


def _active_warning() -> object:
    """The warning completion barrier owned by this thread, if any."""
    return getattr(_pending, "barrier", None)


class _WarningWork:
    """Separate delivery accounting from the warning completion barrier."""

    def __init__(self, work: Callable[[], object]) -> None:
        from concurrent.futures import Future

        self._work = work
        self.done: Future[None] = Future()
        self._warnings: list[tuple[Callable[[str], None], str]] = []

    def run(self) -> object:
        with _defer_warnings() as warnings:
            try:
                return self._work()
            finally:
                self._warnings.extend(warnings)

    def emit(self) -> None:
        previous = getattr(_pending, "barrier", None)
        _pending.barrier = self.done
        try:
            for sink, message in self._warnings:
                _safe_warn(sink, message)
        finally:
            _pending.barrier = previous
            self.done.set_result(None)
