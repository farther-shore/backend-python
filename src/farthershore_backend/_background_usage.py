"""Usage that no request caused: a running sandbox, stored data, a nightly job."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import NoneType
from typing import Any
from urllib.parse import urlsplit

from ._delivery import PostStreamDelivery
from ._errors import UsageError
from ._http import _HTTP, _HTTPS, HTTPResponse
from ._usage import Usage, _validate_measurement, _warn_unmeasured, _with_properties, dumps
from ._vocabulary import BackgroundUsageStopReason, ErrorCode

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
# The most one measured value, and the most dims, one report may carry.
_MAX_VALUE = 1_000_000_000
_MAX_DIMENSIONS = 20


@dataclass(frozen=True)
class Balance:
    """What a customer has left of the unit their usage is drawn in.

    Attributes:
        unit: The unit's key, such as ``"compute_ms"``.
        remaining: An exact decimal string. It is never below zero.
    """

    unit: str
    remaining: str


@dataclass(frozen=True)
class BackgroundUsageResult:
    """The answer to a report that was counted, now or by an earlier try.

    Attributes:
        stop: Whether this customer's work should end now.
        stop_reason: Why, when ``stop`` is true. ``None`` for a reason this
            version does not know.
        balance: What is left, for usage drawn from a balance.
    """

    stop: bool
    stop_reason: BackgroundUsageStopReason | None = None
    balance: Balance | None = None


class BackgroundUsageReports:
    """The part of a :class:`Client` that reports usage no request caused."""

    _delivery: PostStreamDelivery
    _secret_key: str
    _logger: logging.Logger
    _executor_lock: threading.Lock
    _pending: set[Future[Any]]
    _submit: Callable[[Callable[[], Any]], Future[Any]]

    @contextmanager
    def _in_flight(self) -> Iterator[None]:
        """Track a report the caller's own thread sends, so ``close`` waits for it."""
        done: Future[None] = Future()
        with self._executor_lock:
            self._pending.add(done)
        try:
            yield
        finally:
            with self._executor_lock:
                self._pending.discard(done)
            done.set_result(None)

    def report_background_usage(
        self,
        usage: Usage,
        *,
        source: str,
        subscriber_id: str,
        report_url: str,
        event_id: str,
        occurred_at: datetime,
    ) -> BackgroundUsageResult:
        """Report usage that no request caused, such as a running sandbox.

        The usage is drawn from the customer's balance and counted against
        their limits together with their requests, and the result says whether
        their work should stop. The work has already happened, so a report is
        counted even when nothing is left. The work can only stop when a report
        is answered, so report often.

        It needs no startup call, so a worker that serves no requests can
        report too.

        Args:
            usage: The amount, as :meth:`Context.report` takes it.
            source: The key declared with ``fs.backgroundUsage`` in the business.
            subscriber_id: The customer: ``signed_context.subscriber_id`` of
                one of their requests.
            report_url: The customer's :attr:`Context.report_url`, from one of
                their requests.
            event_id: Your id for this usage, the same on every retry. A
                repeated id is counted once.
            occurred_at: When the usage happened, with a time zone, at most 7
                days ago.

        Raises:
            UsageError: A field is missing or malformed.
            ReportError: The usage is not confirmed. When ``platform_status``
                is ``None``, 429 or 5xx, report it again later with the same
                ``event_id``, which never counts twice. Any other status is a
                refusal: fix its cause first.
        """
        with self._in_flight():
            body = _event_body(
                usage,
                source=source,
                subscriber_id=subscriber_id,
                event_id=event_id,
                occurred_at=occurred_at,
                on_warn=self._logger.warning,
            )
            return self._send(report_url, body)

    async def report_background_usage_async(
        self,
        usage: Usage,
        *,
        source: str,
        subscriber_id: str,
        report_url: str,
        event_id: str,
        occurred_at: datetime,
    ) -> BackgroundUsageResult:
        """Like :meth:`report_background_usage`, without blocking the event loop."""
        body = _event_body(
            usage,
            source=source,
            subscriber_id=subscriber_id,
            event_id=event_id,
            occurred_at=occurred_at,
            on_warn=self._logger.warning,
        )
        # The delivery runs to its end even if this task is cancelled.
        result: BackgroundUsageResult = await asyncio.shield(
            asyncio.wrap_future(self._submit(lambda: self._send(report_url, body)))
        )
        return result

    def _send(self, report_url: str, body: bytes) -> BackgroundUsageResult:
        _check_report_url(report_url)
        return self._delivery.send(report_url, self._secret_key, body, _read_answer)


def _event_body(
    usage: Usage,
    *,
    source: str,
    subscriber_id: str,
    event_id: str,
    occurred_at: datetime,
    on_warn: Callable[[str], None],
) -> bytes:
    """Return the report's JSON body.

    Raises:
        UsageError: A field is missing or malformed.
    """
    for name, value in (
        ("source", source),
        ("subscriber_id", subscriber_id),
        ("event_id", event_id),
    ):
        if not isinstance(value, str) or not value.strip():
            raise _invalid(f"background usage needs {name}")
    if not isinstance(occurred_at, datetime) or occurred_at.tzinfo is None:
        raise _invalid("occurred_at must be a datetime with a time zone")
    instant = occurred_at.astimezone(UTC).replace(tzinfo=None)
    event: dict[str, Any] = {
        "source": source,
        "subscriberId": subscriber_id,
        "eventId": event_id,
        "occurredAt": instant.isoformat(timespec="milliseconds") + "Z",
    }
    if usage.units_consumed is not None:
        event["unitsConsumed"] = dict(sorted(usage.units_consumed.items()))
    if usage._units_only():
        _warn_unmeasured(usage.properties, on_warn)
    else:
        measurement = _validate_measurement(usage)
        _check_platform_limits(usage)
        event["measurement"] = _with_properties(measurement, usage.properties, on_warn)
    return dumps(event)


def _check_platform_limits(usage: Usage) -> None:
    """Refuse a validated measurement the platform would refuse, so it is not sent."""
    for measure, value in (usage.values or {}).items():
        if value > _MAX_VALUE:
            raise UsageError(
                ErrorCode.INVALID_METER_VALUE,
                f"values[{measure!r}] must be at most {_MAX_VALUE} in one background usage report",
            )
    if len(usage.dims or {}) > _MAX_DIMENSIONS:
        raise UsageError(
            ErrorCode.INVALID_METER_VALUE,
            f"a background usage report carries at most {_MAX_DIMENSIONS} dims",
        )


def _check_report_url(address: str) -> None:
    """Refuse an address the secret key would reach in the clear."""
    try:
        parts = urlsplit(address)
        scheme, host = parts.scheme, parts.hostname
    except (AttributeError, TypeError, ValueError) as error:
        raise _invalid("report_url must be an https address") from error
    if not host or (scheme != _HTTPS and (scheme != _HTTP or host not in _LOOPBACK)):
        raise _invalid("report_url must be an https address")


def _read_answer(response: HTTPResponse) -> BackgroundUsageResult:
    """Read the platform's answer to a report it counted.

    Raises:
        ValueError: It is not the platform's answer.
    """
    answer = json.loads(response.body)
    if (
        not isinstance(answer, dict)
        or answer.get("accepted") is not True
        or not isinstance(answer.get("stop"), bool)
        or not isinstance(answer.get("stopReason"), (str, NoneType))
        or not _is_balance(answer.get("balance"))
    ):
        raise ValueError("the platform's answer to the report was not understood")
    reason = None
    if answer.get("stopReason") in set(BackgroundUsageStopReason):
        reason = BackgroundUsageStopReason(answer["stopReason"])
    balance = None
    left = answer.get("balance")
    if left is not None:
        balance = Balance(unit=left["unit"], remaining=left["remaining"])
    return BackgroundUsageResult(stop=answer["stop"], stop_reason=reason, balance=balance)


def _is_balance(left: object) -> bool:
    if left is None:
        return True
    return (
        isinstance(left, dict)
        and isinstance(left.get("unit"), str)
        and isinstance(left.get("remaining"), str)
    )


def _invalid(message: str) -> UsageError:
    return UsageError(ErrorCode.INVALID_BACKGROUND_USAGE, message)
