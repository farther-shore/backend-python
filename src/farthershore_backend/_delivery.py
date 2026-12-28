"""Delivering usage that cannot ride a response: it has started, or there is none."""

from __future__ import annotations

import email.utils
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

from . import _names, _wire
from ._errors import FartherShoreError, ReportError
from ._http import HTTPClient, HTTPRequest, HTTPResponse
from ._platform import Metering, error_body
from ._usage import MEASUREMENTS_VERSION, Measurement, dumps, meter_totals

if TYPE_CHECKING:
    from ._context import Context

_TIMEOUT = 10.0
_MAX_RETRY_AFTER = 10.0
_RETRY_DELAYS = (0.1, 0.25, 0.5)

_Answer = TypeVar("_Answer")


class PostStreamDelivery:
    """Sends usage to the platform, retrying what can be retried."""

    def __init__(
        self,
        *,
        api_url: str,
        transport: HTTPClient,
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
        metering = self.require_metering()
        meters = meter_totals(measurements)
        self._check_limits(metering, meters)
        event: dict[str, Any] = {
            "requestId": context.request_id,
            "subscriptionId": signed.subscription_id,
            "nonce": str(uuid.uuid4()),
            "meters": meters,
        }
        # Who the request was for, its route and plan, and when the usage was
        # reported (the same on every retry), so that it appears in analytics.
        # A request that names no customer names none of them.
        if signed.subscriber_id:
            event["subscriberId"] = signed.subscriber_id
            if context.route_id:
                event["routeId"] = context.route_id
            if signed.compiled_plan_id:
                event["compiledPlanId"] = signed.compiled_plan_id
            reported = datetime.fromtimestamp(self._now(), tz=UTC).replace(tzinfo=None)
            event["occurredAt"] = reported.isoformat(timespec="milliseconds") + "Z"
        if units is not None:
            event["unitsConsumed"] = units
        if measurements:
            event["measurementsVersion"] = MEASUREMENTS_VERSION
            event["measurements"] = measurements
        body = dumps(event)
        # The gateway signs the address into every request. The configured one
        # covers only a context without it.
        endpoint = context.report_url or metering.endpoint
        if not endpoint.startswith(("http://", "https://")):
            endpoint = self._api_url + endpoint
        self.send(endpoint, metering.credential, body, lambda _: None)

    def require_metering(self) -> Metering:
        """Return the metering configuration of a backend that may report.

        Raises:
            ReportError: Metering is not enabled, or the configuration could
                not be loaded.
        """
        try:
            metering = self._metering()
        except FartherShoreError as error:
            raise ReportError(str(error)) from error
        if not metering.enabled:
            raise ReportError("metering is not enabled")
        return metering

    def send(
        self, endpoint: str, credential: str, body: bytes, read: Callable[[HTTPResponse], _Answer]
    ) -> _Answer:
        """Sign one report and send it until the platform answers.

        Returns what ``read`` takes from the accepting answer. An answer it
        cannot read is sent again like a broken connection: every try sends the
        same bytes, which never count twice.

        Raises:
            ReportError: The platform did not take it.
        """
        return self._send(
            HTTPRequest(
                method=_names.METHOD_POST,
                url=endpoint,
                headers={
                    _names.HEADER_AUTHORIZATION: _names.BEARER + credential,
                    _names.HEADER_CONTENT_TYPE: _names.JSON,
                    _names.HEADER_ACCEPT: _names.JSON,
                    _names.HEADER_METERING_SIGNATURE: _wire.hmac_base64url(body, credential),
                },
                body=body,
                timeout=_TIMEOUT,
            ),
            read,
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

    def _send(self, request: HTTPRequest, read: Callable[[HTTPResponse], _Answer]) -> _Answer:
        attempt = 0
        while True:
            response: HTTPResponse | None = None
            failure: Exception | None = None
            try:
                response = self._transport(request)
                if 200 <= response.status <= 299:
                    return read(response)
            except Exception as error:
                response = None
                failure = error
            retryable = response is None or response.status == 429 or response.status >= 500
            if not retryable or attempt >= len(_RETRY_DELAYS):
                if response is None:
                    raise ReportError(str(failure)) from failure
                code, message = error_body(response)
                reason = f"the platform returned HTTP {response.status}"
                if code:
                    reason += f" {code}"
                raise ReportError(
                    reason,
                    platform_code=code or None,
                    platform_message=message or None,
                    platform_status=response.status,
                )
            delay = _RETRY_DELAYS[attempt]
            retry_after = None
            if response is not None:
                retry_after = self._retry_after(response.headers.get(_names.LOWER_RETRY_AFTER))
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
                at = at.replace(tzinfo=UTC)
            return max(0.0, at.timestamp() - self._now())
        # `not >= 0` also refuses NaN, which no comparison accepts.
        if not seconds >= 0:
            return None
        return seconds
