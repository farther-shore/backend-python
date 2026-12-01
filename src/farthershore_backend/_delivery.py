"""Delivering usage that was reported after a response had started."""

from __future__ import annotations

import email.utils
import uuid
from collections.abc import Callable
from datetime import timezone
from typing import TYPE_CHECKING, Any

from . import _wire
from ._errors import FartherShoreError, ReportError
from ._http import HTTPRequest, HTTPResponse, Transport
from ._platform import Metering, error_body
from ._usage import MEASUREMENTS_VERSION, Measurement, dumps, meter_totals

if TYPE_CHECKING:
    from ._context import Context

_TIMEOUT = 10.0
_MAX_RETRY_AFTER = 10.0
_RETRY_DELAYS = (0.1, 0.25, 0.5)


class PostStreamDelivery:
    """Sends one request's usage to the platform, retrying what can be retried."""

    def __init__(
        self,
        *,
        api_url: str,
        transport: Transport,
        metering: Callable[[], Metering],
        now: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self._api_url = api_url
        self._transport = transport
        self._metering = metering
        self._now = now
        self._sleep = sleep

    def deliver(
        self, context: Context, measurements: list[Measurement], units: dict[str, str] | None
    ) -> None:
        """Deliver usage for a verified request.

        Raises:
            ReportError: The usage could not be recorded.
        """
        signed = context.signed_context
        if signed is None or not signed.subscription_id:
            raise ReportError(
                "this request carries no subscription, so usage reported after the response "
                "starts cannot be attributed; report before the response starts"
            )
        try:
            metering = self._metering()
        except FartherShoreError as error:
            raise ReportError(str(error)) from error
        if not metering.enabled:
            raise ReportError("metering is not enabled")
        meters = meter_totals(measurements)
        if not meters:
            raise ReportError("usage delivered after the response starts must name a meter")
        self._check_limits(metering, meters)
        event: dict[str, Any] = {
            "requestId": context.request_id,
            "subscriptionId": signed.subscription_id,
            "nonce": str(uuid.uuid4()),
            "meters": meters,
        }
        if units is not None:
            event["unitsConsumed"] = units
        if measurements:
            event["measurementsVersion"] = MEASUREMENTS_VERSION
            event["measurements"] = measurements
        body = dumps(event)
        endpoint = metering.endpoint
        if not endpoint.startswith(("http://", "https://")):
            endpoint = self._api_url + endpoint
        self._send(
            HTTPRequest(
                method="POST",
                url=endpoint,
                headers={
                    "Authorization": f"Bearer {metering.credential}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    _wire.HEADER_METERING_SIGNATURE: _wire.hmac_base64url(
                        body, metering.credential
                    ),
                },
                body=body,
                timeout=_TIMEOUT,
            )
        )

    @staticmethod
    def _check_limits(metering: Metering, meters: dict[str, int]) -> None:
        for meter, quantity in meters.items():
            if metering.allowed_meters and meter not in metering.allowed_meters:
                raise ReportError(f"meter {meter!r} is not one this secret key may report")
            if metering.per_event_max > 0 and quantity > metering.per_event_max:
                raise ReportError(
                    f"meter {meter!r} quantity {quantity} exceeds the per-report maximum"
                )

    def _send(self, request: HTTPRequest) -> None:
        attempt = 0
        while True:
            response: HTTPResponse | None = None
            failure: Exception | None = None
            try:
                response = self._transport(request)
                if 200 <= response.status <= 299:
                    return
            except Exception as error:
                failure = error
            retryable = response is None or response.status == 429 or response.status >= 500
            if not retryable or attempt >= len(_RETRY_DELAYS):
                if response is None:
                    raise ReportError(str(failure)) from failure
                code, message = error_body(response)
                raise ReportError(
                    f"the platform returned HTTP {response.status}" + (f" {code}" if code else ""),
                    code=code or None,
                    message=message or None,
                    status=response.status,
                )
            delay = _RETRY_DELAYS[attempt]
            retry_after = (
                self._retry_after(response.headers.get("retry-after")) if response else None
            )
            if retry_after is not None:
                delay = min(retry_after, _MAX_RETRY_AFTER)
            self._sleep(delay)
            attempt += 1

    def _retry_after(self, raw: str | None) -> float | None:
        if not raw:
            return None
        try:
            seconds = float(raw)
        except ValueError:
            try:
                at = email.utils.parsedate_to_datetime(raw)
            except (TypeError, ValueError):
                return None
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            return max(0.0, at.timestamp() - self._now())
        return seconds if seconds >= 0 else None
