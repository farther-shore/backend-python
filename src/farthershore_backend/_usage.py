from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from . import _names, _wire
from . import _vocabulary as v
from ._errors import ReportError, UsageError
from ._product_events import Properties, compact
from ._properties import MAX_PROPERTY_BYTES, keep_storable, storable_text
from ._request_analytics import RequestAnalytics
from ._track import record_event
from ._vocabulary import ErrorCode, Transport
from ._warnings import _defer_warnings, _safe_warn, quoted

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
_PROPERTIES = "properties"
_MAX_PROPERTIES = 3
_UNMEASURED_PROPERTIES = (
    "a usage report left out its properties: they describe a measurement, so they need "
    "a meter and values. The usage was reported."
)
_TOO_MANY_PROPERTIES = (
    f"a request's usage left out its properties: with them it needs more than {_MAX_MEASUREMENTS} "
    "measurements, one for each meter and set of properties. Give properties fewer different "
    "values. The usage was reported."
)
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
        properties: Text or booleans that describe the measurement for
            analytics only, such as ``{"region": "eu", "cached": True}``. They
            need a meter and values, need no declaration and never change what
            a call costs. A measurement carries up to 3, a name is lowercase
            letters, digits and ``_``, and text is up to 64 bytes on one line.
            One that does not fit is left out with a logged warning, and the
            usage is still reported.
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
    properties: Mapping[str, str | bool] | None = None
    units_consumed: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        # Keep a read-only copy of each map, so the report that was validated
        # is the one sent, even if the caller changes its own dict later.
        for name in ("values", "dims", "properties", "units_consumed"):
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


def _with_properties(
    measurement: Measurement, given: object, on_warn: Callable[[str], None] | None
) -> Measurement:
    """Add the properties analytics can store, in name order, and warn about the others."""
    kept, dropped = keep_storable(given, _MAX_PROPERTIES, storable_text)
    if dropped:
        names = ", ".join(map(quoted, dropped))
        _safe_warn(
            on_warn,
            f"a usage report left out what analytics cannot store: properties {names}. "
            f"A measurement carries up to {_MAX_PROPERTIES}; a name is "
            'lowercase letters, digits and "_", a value is a boolean or up to '
            f"{MAX_PROPERTY_BYTES} bytes of text on one line. The usage was reported.",
        )
    if not kept:
        return measurement
    return {**measurement, _PROPERTIES: kept}


def _warn_unmeasured(given: object, on_warn: Callable[[str], None] | None) -> None:
    """Warn when an entry with no measurement carries properties: they are not sent."""
    if given is None or (isinstance(given, Mapping) and not given):
        return
    _safe_warn(on_warn, _UNMEASURED_PROPERTIES)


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


def merge(
    measurements: Sequence[Measurement], on_warn: Callable[[str], None] | None
) -> list[Measurement]:
    """Combine measurements of one meter and one set of properties, summing its measures.

    Properties are for analytics only, so they never cost a report its usage:
    when they split it into more measurements than a request may carry, they are
    left out with a warning.
    """
    merged = _grouped(measurements)
    if len(merged) > _MAX_MEASUREMENTS:
        merged = _grouped([{key: m[key] for key in m if key != _PROPERTIES} for m in measurements])
        if len(merged) > _MAX_MEASUREMENTS:
            raise UsageError(
                ErrorCode.INVALID_METER_VALUE,
                f"one request may report at most {_MAX_MEASUREMENTS} meters",
            )
        _safe_warn(on_warn, _TOO_MANY_PROPERTIES)
    return merged


def _grouped(measurements: Sequence[Measurement]) -> list[Measurement]:
    merged: dict[tuple[Any, ...], Measurement] = {}
    for measurement in measurements:
        identity = (measurement[_METER], *sorted(measurement.get(_PROPERTIES, {}).items()))
        existing = merged.get(identity)
        if existing is None:
            merged[identity] = {**measurement, _VALUES: dict(measurement[_VALUES])}
            continue
        values = existing[_VALUES]
        for measure, value in measurement[_VALUES].items():
            values[measure] = values.get(measure, 0) + value
        existing[_VALUES] = dict(sorted(values.items()))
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
    return compact(value, ascii_only=True).encode("ascii")


_REPORTER_TRANSITIONS = {
    "open": {
        "stamp": "stamped",
        "enqueue": "post_stream_pending",
        "finish": "open",
        "discard": "open",
    },
    "stamped": {"stamp": "stamped", "finish": "stamped", "discard": "open"},
    "post_stream_pending": {"flush": "finalized", "finish": "post_stream_pending"},
    "finalized": {"finish": "finalized"},
}


class Reporter:
    """Carries one request's usage to the platform.

    Uses response headers while open, otherwise one post-stream delivery.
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
        submit_event: Callable[[Callable[[], Any]], Future[Any]],
        post_events: Callable[[list[dict[str, Any]]], None],
        subscriber_id: str,
        on_warn: Callable[[str], None] | None = None,
    ) -> None:
        self._secret_key = secret_key
        self._method = method.upper()
        self._path = path
        self._response = response
        self._deliver = deliver
        self._on_warn = on_warn
        self.submit = submit
        self._lock = threading.Lock()
        # `submit_event` starts `post_events`, which sends a tracked event on its
        # own call: not `submit`, so that an event never queues in front of usage.
        # `subscriber_id` is the request's customer, whose own a dedupe key is.
        self._analytics = RequestAnalytics(self, on_warn, post_events, submit_event, subscriber_id)
        self._stamped: list[Measurement] = []
        self._stamped_units: dict[str, str] | None = None
        self._phase = "open"
        self._pending_measurements: list[Measurement] = []
        self._pending_units: dict[str, str] | None = None
        self._pending_result: Future[ReportResult] = Future()

    def _transition(self, event: str) -> None:
        self._phase = _REPORTER_TRANSITIONS[self._phase].get(event, self._phase)

    def headers_open(self) -> bool:
        return (
            self._response is not None
            and self._phase in ("open", "stamped")
            and self._response.is_open()
        )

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
                _warn_unmeasured(entry.properties, self._on_warn)
                continue
            measurement = _validate_measurement(entry)
            if measurements and _dims_of(measurements[0]) != _dims_of(measurement):
                raise UsageError(
                    ErrorCode.INVALID_METER_VALUE,
                    "one report carries one set of dims: report each set on its own request",
                )
            measurements.append(_with_properties(measurement, entry.properties, self._on_warn))
        units = _sum_units(*unit_maps)
        # A warning says the usage was reported, so it waits until that is true
        # and the lock is free. A report that fails raises instead.
        with _defer_warnings() as warnings:
            measurements = merge(measurements, self._on_warn)
            meter_totals(measurements)
            with self._lock:
                step = self._take(measurements, units)
        for sink, message in warnings:
            _safe_warn(sink, message)
        return step

    def _take(
        self, measurements: list[Measurement], units: dict[str, str] | None
    ) -> ReportResult | Callable[[], ReportResult]:
        """Stamp the usage or queue it for delivery. The caller holds the lock."""
        if self._stamp(measurements, units):
            return ReportResult(Transport.RESPONSE_HEADERS)
        if self._phase == "finalized":
            raise ReportError(
                "this request already delivered its usage after the response started; "
                "pass every Usage to one report call, or use the stream meter"
            )
        if self._stamped or self._stamped_units is not None:
            raise ReportError(
                "this request already reported on the response headers; report all of a "
                "request's usage before the response starts"
            )
        if self._phase == "post_stream_pending":
            if self._pending_measurements and any(
                _dims_of(self._pending_measurements[0]) != _dims_of(m) for m in measurements
            ):
                raise ReportError("one post-stream batch carries one set of dims")
            combined = merge([*self._pending_measurements, *measurements], self._on_warn)
            meter_totals(combined)
            combined_units = _sum_units(self._pending_units, units)
            self._pending_measurements = combined
            self._pending_units = combined_units
        else:
            self._pending_result = Future()
            self._pending_measurements = measurements
            self._pending_units = units
            self._transition("enqueue")
        result = self._pending_result
        return lambda: self._flush(result)

    def _flush(self, result: Future[ReportResult]) -> ReportResult:
        with self._lock:
            batch = None
            batch_units = None
            if self._phase == "post_stream_pending":
                self._transition("flush")
                batch = self._pending_measurements
                batch_units = self._pending_units
                self._pending_measurements = []
                self._pending_units = None
        if batch is not None:
            try:
                self._deliver(batch, batch_units)
                result.set_result(ReportResult(Transport.POST_STREAM))
            except Exception as error:
                result.set_exception(error)
                code = None
                if isinstance(error, ReportError):
                    code = error.platform_code
                _safe_warn(
                    self._on_warn, f"post_stream usage delivery failed: {code or 'delivery_failed'}"
                )
        return result.result()

    def owns_failure(self, error: Exception) -> bool:
        """Whether this error already belongs to the terminal delivery outcome."""
        return self._pending_result.done() and self._pending_result.exception() is error

    def discard(self) -> bool:
        """Forget usage stamped for a response that was never sent.

        Returns whether there was any.
        """
        with self._lock:
            had = bool(self._stamped) or self._stamped_units is not None
            self._analytics.costs = []
            self._stamped, self._stamped_units = [], None
            self._transition("discard")
            return had

    def report(self, usage: Sequence[Usage]) -> ReportResult:
        step = self.prepare(usage)
        if isinstance(step, ReportResult):
            return step
        return step()

    def track(
        self,
        name: str,
        properties: Properties | None = None,
        *,
        dedupe_key: str | None = None,
        at: int | None = None,
    ) -> None:
        """Start sending an event on its own call, whatever becomes of the response.

        Raises:
            ProductEventError: The event is malformed.
        """
        self._analytics.track(name, properties, dedupe_key=dedupe_key, at=at)

    def record(
        self,
        name: str,
        properties: object = None,
        *,
        at: object = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Track an event for a builder: never raises, and warns of what it leaves out."""
        record_event(self.track, self._on_warn, name, properties, at=at, dedupe_key=dedupe_key)

    def cost(self, category: str, **options: Any) -> None:
        """Accumulate costs on this request."""
        self._analytics.cost(category, **options)

    def stamp_analytics(self, prepare: Callable[[], list[dict[str, Any]]]) -> bool:
        """Own cost preparation, phase checking and commit under the response lock."""
        with self._lock:
            costs = prepare()
            try:
                if not self.headers_open():
                    return False
                if self._phase != "open" and not self._stamp([], None, costs=costs):
                    return False
            except Exception:
                return False
            self._analytics.costs = costs
            return True

    def finish(self) -> None:
        """Warn once if response completion leaves pending costs unsent."""
        # Settle under the lock: a concurrent stamp must never see costs
        # this finish is about to clear. Builder warnings run after release.
        with self._lock, _defer_warnings() as warnings:
            if self._phase != "stamped":
                self._analytics.warn_costs()
            self._transition("finish")
        for sink, message in warnings:
            _safe_warn(sink, message)

    def _stamp(
        self,
        measurements: list[Measurement],
        units: dict[str, str] | None,
        *,
        costs: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Write the request's whole usage so far onto the response headers."""
        response = self._response
        if (
            response is None
            or self._phase not in ("open", "stamped")
            or not self._secret_key
            or not response.is_open()
        ):
            return False
        if self._stamped and any(
            _dims_of(self._stamped[0]) != _dims_of(measurement) for measurement in measurements
        ):
            return False
        everything = merge([*self._stamped, *measurements], self._on_warn)
        totals = meter_totals(everything)
        all_units = _sum_units(self._stamped_units, units)
        payload: dict[str, Any] = {"method": self._method, "path": self._path}
        if everything:
            payload["rawDimsUnits"] = totals
            payload["measurementsVersion"] = MEASUREMENTS_VERSION
            payload["measurements"] = everything
        if all_units is not None:
            payload["unitsConsumed"] = all_units
        if not everything and all_units is None:
            return False
        all_costs = self._analytics.costs
        if costs is not None:
            all_costs = costs
        if all_costs:
            payload[v.COSTS_VERSION] = v.PRODUCT_COSTS_VERSION
            payload[v.COSTS] = all_costs
        body = dumps(payload)
        headers = self._compute_headers(body)
        if not headers or not response.set(headers):
            return False
        self._transition("stamp")
        self._stamped, self._stamped_units = everything, all_units
        return True

    def _compute_headers(self, body: bytes) -> dict[str, str]:
        signature = _wire.hmac_base64url(body, self._secret_key)
        if not signature:
            return {}
        return {
            _names.HEADER_METERING: body.decode("ascii"),
            _names.HEADER_METERING_SIGNATURE: signature,
            _names.HEADER_METERING_TOKEN: self._secret_key,
        }
