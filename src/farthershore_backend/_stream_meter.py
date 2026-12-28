"""Request-local streaming usage accumulator."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping

from ._errors import ReportError, UsageError
from ._usage import (
    _MAX_MEASUREMENTS,
    _MAX_SAFE_INTEGER,
    _METER,
    _VALUES,
    Reporter,
    ReportResult,
    Usage,
    _dims_of,
    _sum_units,
    _validate_measurement,
)
from ._vocabulary import ErrorCode, Transport
from ._warnings import _defer_warnings, _safe_warn


class StreamMeter:
    """Accumulates the usage of a response produced over time.

    Get one from :meth:`Context.meter_stream`. It is safe to use from more
    than one thread.
    """

    def __init__(self, reporter: Reporter, warning: str | None) -> None:
        self._reporter = reporter
        self._warning = warning
        # Held only to read or change the totals, never across a delivery.
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._totals: dict[str, dict[str, int]] = {}
        self._dims: dict[str, str] | None = None
        self._units: dict[str, str] | None = None
        self._properties: dict[str, str | bool] = {}
        self._done = False
        self._result: ReportResult | None = None
        self._error: Exception | None = None

    @property
    def ended(self) -> bool:
        """Whether the meter has ended."""
        with self._lock:
            return self._done

    @property
    def warning(self) -> str | None:
        """Set when the route does not declare post-stream billing.

        Usage reported after the response starts would not be recorded.
        """
        return self._warning

    def add(self, usage: Usage) -> None:
        """Accumulate usage.

        ``properties`` describe the whole stream: a later value replaces an
        earlier one of the same name.

        Raises:
            UsageError: The usage is malformed, its ``dims`` differ from usage
                added earlier, or the meter has already ended.
        """
        with self._lock:
            if self._done:
                raise UsageError(
                    ErrorCode.INVALID_METER_VALUE,
                    "add was called after the stream meter ended; this request's usage has "
                    "already been reported",
                )
            if not isinstance(usage, Usage):
                raise UsageError(ErrorCode.INVALID_METER_KEY, "add takes a Usage value")
            if not usage._units_only():
                measurement = _validate_measurement(usage)
                dims = _dims_of(measurement)
                if self._dims is not None and self._dims != dims:
                    raise UsageError(
                        ErrorCode.INVALID_METER_VALUE,
                        "every measurement on one request carries the same dims",
                    )
                meter = measurement[_METER]
                if meter not in self._totals and len(self._totals) >= _MAX_MEASUREMENTS:
                    raise UsageError(
                        ErrorCode.INVALID_METER_VALUE,
                        f"one request may report at most {_MAX_MEASUREMENTS} meters",
                    )
                totals = self._totals.get(meter, {})
                added = sum(measurement[_VALUES].values())
                if sum(totals.values()) + added > _MAX_SAFE_INTEGER:
                    raise UsageError(
                        ErrorCode.INVALID_METER_VALUE,
                        f"the running total of {meter!r} exceeds 2^53-1",
                    )
                units = _sum_units(self._units, usage.units_consumed)
                self._dims = dims
                self._totals[meter] = totals
                for measure, value in measurement[_VALUES].items():
                    totals[measure] = totals.get(measure, 0) + value
                self._units = units
            elif usage.units_consumed is not None:
                self._units = _sum_units(self._units, usage.units_consumed)
            if isinstance(usage.properties, Mapping):
                self._properties.update(usage.properties)

    def end(self) -> ReportResult:
        """Report everything added so far, once.

        Later calls return the first call's result, or raise its error.
        Returning from the handler without calling ``end`` is fine: the
        middleware ends the meter.

        Raises:
            ReportError: The usage could not be recorded.
        """
        usage = self._close()
        if usage is None:
            return self._outcome()
        if not usage:
            return self._complete(lambda: ReportResult(Transport.POST_STREAM))
        return self._complete(lambda: self._reporter.report(usage))

    async def end_async(self) -> ReportResult:
        """Like :meth:`end`, without blocking the event loop."""
        usage = self._close()
        if usage is None:
            if self._finished.is_set():
                return self._outcome()
            return await asyncio.to_thread(self._outcome)
        if not usage:
            return self._complete(lambda: ReportResult(Transport.POST_STREAM))
        try:
            step = self._reporter.prepare(usage)
        except (ReportError, UsageError) as error:
            failure = error
            return self._complete(lambda: _raise(failure))
        if isinstance(step, ReportResult):
            return self._complete(lambda: step)
        # The delivery runs to its end even if this task is cancelled.
        delivery = self._reporter.submit(lambda: self._complete(step))
        result: ReportResult = await asyncio.shield(asyncio.wrap_future(delivery))
        return result

    def _close(self) -> list[Usage] | None:
        """End the meter and return its totals, or ``None`` if it had ended."""
        with self._lock:
            if self._done:
                return None
            self._done = True
            usage = [
                Usage(
                    meter=meter,
                    values=values,
                    dims=self._dims or None,
                    properties=self._properties or None,
                )
                for meter, values in self._totals.items()
            ]
            if self._units is not None:
                # With no measurement to carry them, the reporter warns of the properties.
                unmeasured = None
                if not usage:
                    unmeasured = self._properties
                usage.append(Usage(units_consumed=self._units, properties=unmeasured))
            return usage

    def _complete(self, run: Callable[[], ReportResult]) -> ReportResult:
        with _defer_warnings() as warnings:
            try:
                self._result = run()
            except (ReportError, UsageError) as error:
                self._error = error
            finally:
                self._finished.set()
        for sink, message in warnings:
            _safe_warn(sink, message)
        return self._outcome()

    def _outcome(self) -> ReportResult:
        self._finished.wait()
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result

    def discard(self) -> bool:
        """End the meter without reporting, for a response that was never sent.

        Returns whether it held any usage.
        """
        with self._lock:
            if self._done:
                return False
            self._done = True
            self._error = ReportError("the response was never sent, so its usage is not recorded")
            self._finished.set()
            return bool(self._totals) or self._units is not None

    def abort(self) -> ReportResult:
        """End the meter when the stream stops early.

        Usage already added is still reported: the caller received that
        output.
        """
        return self.end()

    async def abort_async(self) -> ReportResult:
        """Like :meth:`abort`, without blocking the event loop."""
        return await self.end_async()


def _raise(error: Exception) -> ReportResult:
    raise error
