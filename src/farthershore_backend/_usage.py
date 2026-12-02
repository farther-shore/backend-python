from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from . import _names, _wire
from ._errors import ReportError, UsageError
from ._vocabulary import ErrorCode, Transport

MEASUREMENTS_VERSION = 1
_MAX_UNITS_ENTRIES = 16
_UNITS_SCALE = 10**9
_MAX_SAFE_INTEGER = 2**53 - 1
# The platform discards a report that names more meters than this.
_MAX_MEASUREMENTS = 50

_KEY = re.compile(r"[a-z0-9_]{1,64}")
_DIM_VALUE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_UNIT_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_UNIT_VALUE = re.compile(r"(0|[1-9][0-9]{0,8})(?:\.([0-9]{1,9}))?")
# Names every JSON object carries in JavaScript; the platform refuses them as
# meter, measure and unit keys.
_RESERVED_KEYS = frozenset(
    {
        "constructor",
        "__defineGetter__",
        "__defineSetter__",
        "hasOwnProperty",
        "__lookupGetter__",
        "__lookupSetter__",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "toString",
        "valueOf",
        "__proto__",
        "toLocaleString",
        "prototype",
    }
)

Measurement = dict[str, Any]
# The keys of one measurement on the wire.
_METER = "meter"
_VALUES = "values"
_DIMS = "dims"
Deliver = Callable[[list[Measurement], "dict[str, str] | None"], None]


@dataclass(frozen=True, kw_only=True)
class Usage:
    """One report of what a request used.

    Report measurements, never money: ``values`` are observed facts such as
    tokens or rows, and the platform owns what they cost. Every field is a
    keyword, and a malformed report is refused when it is built::

        Usage(meter="model_usage", values={"input_tokens": 1200})
        Usage(meter="model_usage", values={"input_tokens": 1200}, dims={"model": "fast"})
        Usage(units_consumed={"credits": "7.5"})

    Attributes:
        meter: The meter's key as declared in the business, such as
            ``"model_usage"``.
        values: The measures observed, such as ``{"input_tokens": 1200}``.
            Each must be a non-negative integer.
        dims: The catalog entry the values were produced under, such as
            ``{"model": "fast"}``. Every measurement on one request shares
            one set.
        units_consumed: What the request consumed of the business's usage
            unit, keyed by unit, as exact decimal strings such as
            ``{"credits": "7.5"}``. Set it alone, or alongside a measurement,
            when the route's cost is reported by the backend.

    Raises:
        UsageError: The report is malformed.
    """

    meter: str | None = None
    values: Mapping[str, int] | None = None
    dims: Mapping[str, str] | None = None
    units_consumed: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        # Keep a read-only copy of each map, so the report that was validated
        # is the one sent, even if the caller changes its own dict later.
        for name in ("values", "dims", "units_consumed"):
            value = getattr(self, name)
            if isinstance(value, Mapping):
                object.__setattr__(self, name, MappingProxyType(dict(value)))
        if self.meter is None and self.values is None and self.units_consumed is None:
            raise UsageError(
                ErrorCode.INVALID_METER_KEY,
                "a Usage names a meter and its values, or units_consumed",
            )
        if self.units_consumed is not None:
            _validate_units(self.units_consumed)
        if not self._units_only():
            _validate_measurement(self)

    def _units_only(self) -> bool:
        return (
            self.units_consumed is not None
            and self.meter is None
            and self.values is None
            and self.dims is None
        )


@dataclass(frozen=True)
class ReportResult:
    """A report that was recorded.

    Attributes:
        transport: :attr:`Transport.RESPONSE_HEADERS` when the usage rode the
            response as signed headers, :attr:`Transport.POST_STREAM` when it
            was delivered with a separate call after the response had started.
    """

    transport: Transport


class ResponseHeaders(Protocol):
    """The part of a framework's response that usage reporting needs.

    Implementations must be safe to call from more than one thread.
    """

    def is_open(self) -> bool:
        """Return whether response headers can still be set."""
        ...

    def set(self, headers: Mapping[str, str]) -> bool:
        """Set response headers, replacing earlier values.

        Sets all of them or none, and returns whether it did.
        """
        ...


def _validate_measurement(usage: Usage) -> Measurement:
    if (
        not isinstance(usage.meter, str)
        or not _KEY.fullmatch(usage.meter)
        or usage.meter in _RESERVED_KEYS
    ):
        raise UsageError(
            ErrorCode.INVALID_METER_KEY,
            f"meter key {usage.meter!r} must be 1-64 lowercase alphanumeric characters "
            "or underscores",
        )
    if not usage.values:
        raise UsageError(
            ErrorCode.INVALID_METER_KEY, "a report requires at least one measure in values"
        )
    for measure, value in usage.values.items():
        if not isinstance(measure, str) or not _KEY.fullmatch(measure) or measure in _RESERVED_KEYS:
            raise UsageError(
                ErrorCode.INVALID_METER_KEY,
                f"measure key {measure!r} must be 1-64 lowercase alphanumeric characters "
                "or underscores",
            )
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= _MAX_SAFE_INTEGER
        ):
            raise UsageError(
                ErrorCode.INVALID_METER_VALUE,
                f"values[{measure!r}] must be a non-negative integer no larger than 2^53-1",
            )
    for dimension, selector in (usage.dims or {}).items():
        if not isinstance(dimension, str) or not _KEY.fullmatch(dimension):
            raise UsageError(
                ErrorCode.INVALID_METER_KEY,
                f"dimension key {dimension!r} must be 1-64 lowercase alphanumeric "
                "characters or underscores",
            )
        if not isinstance(selector, str) or not _DIM_VALUE.fullmatch(selector):
            raise UsageError(
                ErrorCode.INVALID_METER_KEY,
                f"dims[{dimension!r}] must be a 1-128 character selector value",
            )
    measurement: Measurement = {_METER: usage.meter, _VALUES: dict(sorted(usage.values.items()))}
    if usage.dims:
        measurement[_DIMS] = dict(sorted(usage.dims.items()))
    return measurement


def _validate_units(units: Mapping[str, str]) -> None:
    if not units:
        raise UsageError(
            ErrorCode.INVALID_UNITS_CONSUMED, "units_consumed must name at least one usage unit"
        )
    if len(units) > _MAX_UNITS_ENTRIES:
        raise UsageError(
            ErrorCode.INVALID_UNITS_CONSUMED,
            f"units_consumed may name at most {_MAX_UNITS_ENTRIES} usage units",
        )
    for key, value in units.items():
        if not isinstance(key, str) or not _UNIT_KEY.fullmatch(key) or key in _RESERVED_KEYS:
            raise UsageError(
                ErrorCode.INVALID_UNITS_CONSUMED,
                f"units_consumed key {key!r} must be a usage unit key (1-128 letters, "
                "digits, underscores or hyphens)",
            )
        if not isinstance(value, str) or not _UNIT_VALUE.fullmatch(value):
            raise UsageError(
                ErrorCode.INVALID_UNITS_CONSUMED,
                f"units_consumed[{key!r}] must be a non-negative decimal string with at "
                'most 9 whole and 9 fractional digits, such as "12.5"',
            )


def _sum_units(*all_units: Mapping[str, str] | None) -> dict[str, str] | None:
    """Add validated unit maps exactly, in fixed-point arithmetic."""
    totals: dict[str, int] = {}
    for units in all_units:
        for key, value in (units or {}).items():
            whole, _, fraction = value.partition(".")
            totals[key] = totals.get(key, 0) + int(whole + fraction.ljust(9, "0"))
    if not totals:
        return None
    if len(totals) > _MAX_UNITS_ENTRIES:
        raise UsageError(
            ErrorCode.INVALID_UNITS_CONSUMED,
            f"one request may report at most {_MAX_UNITS_ENTRIES} usage units",
        )
    out: dict[str, str] = {}
    for key in sorted(totals):
        whole_part, fraction_part = divmod(totals[key], _UNITS_SCALE)
        text = str(whole_part)
        digits = f"{fraction_part:09d}".rstrip("0")
        if digits:
            text += "." + digits
        if not _UNIT_VALUE.fullmatch(text):
            raise UsageError(
                ErrorCode.INVALID_UNITS_CONSUMED,
                f"units_consumed[{key!r}] total exceeds 9 whole digits",
            )
        out[key] = text
    return out


def _dims_of(measurement: Measurement) -> dict[str, str]:
    dims: dict[str, str] = measurement.get(_DIMS) or {}
    return dims


def merge(measurements: Sequence[Measurement]) -> list[Measurement]:
    """Combine a request's measurements into one per meter, summing its measures."""
    merged: dict[str, Measurement] = {}
    for measurement in measurements:
        existing = merged.get(measurement[_METER])
        if existing is None:
            merged[measurement[_METER]] = {**measurement, _VALUES: dict(measurement[_VALUES])}
            continue
        values = existing[_VALUES]
        for measure, value in measurement[_VALUES].items():
            values[measure] = values.get(measure, 0) + value
        existing[_VALUES] = dict(sorted(values.items()))
    if len(merged) > _MAX_MEASUREMENTS:
        raise UsageError(
            ErrorCode.INVALID_METER_VALUE,
            f"one request may report at most {_MAX_MEASUREMENTS} meters",
        )
    return list(merged.values())


def meter_totals(measurements: Sequence[Measurement]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for measurement in measurements:
        meter = measurement[_METER]
        totals[meter] = totals.get(meter, 0) + sum(measurement[_VALUES].values())
        if totals[meter] > _MAX_SAFE_INTEGER or any(
            value > _MAX_SAFE_INTEGER for value in measurement[_VALUES].values()
        ):
            raise UsageError(
                ErrorCode.INVALID_METER_VALUE, f"the total reported for {meter!r} exceeds 2^53-1"
            )
    return dict(sorted(totals.items()))


def dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("ascii")


class Reporter:
    """Carries one request's usage to the platform.

    A request uses exactly one transport: response headers while they are
    still open, otherwise a single post-stream delivery.
    """

    def __init__(
        self,
        *,
        secret_key: str,
        method: str,
        path: str,
        response: ResponseHeaders | None,
        deliver: Deliver,
        submit: Callable[[Callable[[], Any]], Future[Any]],
    ) -> None:
        self._secret_key = secret_key
        self._method = method.upper()
        self._path = path
        self._response = response
        self._deliver = deliver
        self.submit = submit
        self._lock = threading.Lock()
        self._stamped: list[Measurement] = []
        self._stamped_units: dict[str, str] | None = None
        self._delivered = False

    def headers_open(self) -> bool:
        return self._response is not None and not self._delivered and self._response.is_open()

    def prepare(self, usage: Sequence[Usage]) -> ReportResult | Callable[[], ReportResult]:
        """Validate and stamp the usage, or return the call that delivers it."""
        if not usage:
            raise UsageError(ErrorCode.INVALID_METER_KEY, "report needs at least one Usage")
        measurements: list[Measurement] = []
        unit_maps: list[Mapping[str, str]] = []
        for entry in usage:
            if not isinstance(entry, Usage):
                raise UsageError(ErrorCode.INVALID_METER_KEY, "report takes Usage values")
            if entry.units_consumed is not None:
                unit_maps.append(entry.units_consumed)
            if entry._units_only():
                continue
            measurement = _validate_measurement(entry)
            if measurements and _dims_of(measurements[0]) != _dims_of(measurement):
                raise UsageError(
                    ErrorCode.INVALID_METER_VALUE,
                    "one report carries one set of dims: report each set on its own request",
                )
            measurements.append(measurement)
        units = _sum_units(*unit_maps)
        measurements = merge(measurements)
        meter_totals(measurements)

        with self._lock:
            if self._stamp(measurements, units):
                return ReportResult(Transport.RESPONSE_HEADERS)
            if self._delivered:
                raise ReportError(
                    "this request already delivered its usage after the response started; "
                    "pass every Usage to one report call, or use the stream meter"
                )
            if self._stamped or self._stamped_units is not None:
                raise ReportError(
                    "this request already reported on the response headers; report all of a "
                    "request's usage before the response starts"
                )
            if not measurements:
                raise ReportError(
                    "usage units alone cannot be delivered after the response starts; report "
                    "them before the response starts, or together with a measurement"
                )
            self._delivered = True

        def deliver() -> ReportResult:
            self._deliver(measurements, units)
            return ReportResult(Transport.POST_STREAM)

        return deliver

    def discard(self) -> bool:
        """Forget usage stamped for a response that was never sent.

        Returns whether there was any.
        """
        with self._lock:
            had = bool(self._stamped) or self._stamped_units is not None
            self._stamped, self._stamped_units = [], None
            return had

    def report(self, usage: Sequence[Usage]) -> ReportResult:
        step = self.prepare(usage)
        if isinstance(step, ReportResult):
            return step
        return step()

    def _stamp(self, measurements: list[Measurement], units: dict[str, str] | None) -> bool:
        """Write the request's whole usage so far onto the response headers."""
        response = self._response
        if response is None or self._delivered or not self._secret_key or not response.is_open():
            return False
        if self._stamped and any(
            _dims_of(self._stamped[0]) != _dims_of(measurement) for measurement in measurements
        ):
            return False
        everything = merge([*self._stamped, *measurements])
        totals = meter_totals(everything)
        all_units = _sum_units(self._stamped_units, units)
        payload: dict[str, Any] = {"method": self._method, "path": self._path}
        if everything:
            payload["rawDimsUnits"] = totals
            payload["measurementsVersion"] = MEASUREMENTS_VERSION
            payload["measurements"] = everything
        if all_units is not None:
            payload["unitsConsumed"] = all_units
        body = dumps(payload)
        if not response.set(
            {
                _names.HEADER_METERING: body.decode("ascii"),
                _names.HEADER_METERING_SIGNATURE: _wire.hmac_base64url(body, self._secret_key),
                _names.HEADER_METERING_TOKEN: self._secret_key,
            }
        ):
            return False
        self._stamped, self._stamped_units = everything, all_units
        return True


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
                Usage(meter=meter, values=values, dims=self._dims or None)
                for meter, values in self._totals.items()
            ]
            if self._units is not None:
                usage.append(Usage(units_consumed=self._units))
            return usage

    def _complete(self, run: Callable[[], ReportResult]) -> ReportResult:
        try:
            self._result = run()
        except (ReportError, UsageError) as error:
            self._error = error
        finally:
            self._finished.set()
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
