"""Request-local analytics events and pure signed batches."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import _vocabulary as v
from ._errors import FartherShoreError
from ._http import HTTPClient, HTTPRequest, PooledTransport
from ._product_analytics_id import (
    MonotonicIdFactory,
    chars,
    derive_product_analytics_id,
    size,
)
from ._product_analytics_id import (
    compact as compact,
)
from ._product_analytics_id import (
    encode_id as encode_id,
)
from ._product_analytics_id import (
    secrets as secrets,
)
from ._product_costs import CostFactory, json_safe_integer, validate_cost_array
from ._wire import encode_base64url, loads_strict

Properties = Mapping[str, str | int | float | bool]


class ProductEventError(FartherShoreError, ValueError):
    """An analytics failure with a contract code and actionable message."""

    def __init__(self, code: v.ProductEventErrorCode, message: str) -> None:
        super().__init__(code, message)


def fail(code: v.ProductEventErrorCode, message: str) -> NoReturn:
    raise ProductEventError(code, message)


def valid_time(value: Any) -> None:
    if json_safe_integer(value) is None:
        fail(v.ProductEventErrorCode.INVALID_EVENT_TIME, "Use nonnegative safe epoch milliseconds.")


def valid_name(name: Any) -> None:
    if (
        not isinstance(name, str)
        or chars(name) > v.PRODUCT_EVENT_NAME_CHARS
        or not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*", name)
    ):
        fail(
            v.ProductEventErrorCode.INVALID_EVENT_NAME,
            "Use lowercase dot-separated event names, at most 64 characters, e.g. report.exported.",
        )


def _finite_number(item: float) -> bool:
    """Whether the number is a finite binary64 value, as JSON.parse reads it."""
    try:
        return math.isfinite(float(item))
    except OverflowError:
        return False


def valid_properties(value: Any) -> None:
    if not isinstance(value, Mapping):
        fail(v.ProductEventErrorCode.INVALID_EVENT_PROPERTY, "Use a flat properties object.")
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or key.strip(v.PRODUCT_EVENT_WHITESPACE) != key
            or chars(key) > v.PRODUCT_EVENT_PROPERTY_KEY_CHARS
        ):
            fail(
                v.ProductEventErrorCode.INVALID_EVENT_PROPERTY,
                "Use trimmed nonempty property keys of at most 128 UTF-16 code units.",
            )
        if isinstance(item, str):
            if chars(item) > v.PRODUCT_EVENT_PROPERTY_STRING_CHARS:
                fail(
                    v.ProductEventErrorCode.INVALID_EVENT_PROPERTY,
                    "Shorten property strings to 256 UTF-16 code units.",
                )
        elif not isinstance(item, (int, float, bool)) or not _finite_number(item):
            fail(
                v.ProductEventErrorCode.INVALID_EVENT_PROPERTY,
                "Flatten properties into strings, finite numbers and booleans.",
            )
    if size(dict(value)) > v.PRODUCT_EVENT_PROPERTIES_BYTES:
        fail(
            v.ProductEventErrorCode.INVALID_EVENT_PROPERTY, "Shorten properties to 2048 JSON bytes."
        )


def exact(value: Any, required: set[str], optional: set[str]) -> None:
    if (
        not isinstance(value, dict)
        or not required <= value.keys()
        or value.keys() - required - optional
    ):
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Use only the documented fields.")


def validate_event(value: Any, *, batch: bool = False) -> None:
    required = {"id", "name"}
    if batch:
        required.add("customer")
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("customer"), str)
            or not value["customer"]
            or value["customer"].strip(v.PRODUCT_EVENT_WHITESPACE) != value["customer"]
        ):
            fail(
                v.ProductEventErrorCode.MISSING_CUSTOMER,
                "Provide a trimmed customer subscriber ID.",
            )
    exact(value, required, {"at", "properties"})
    if not isinstance(value["id"], str) or not re.fullmatch(
        r"[0-7][0-9A-HJKMNP-TV-Z]{25}", value["id"]
    ):
        fail(
            v.ProductEventErrorCode.INVALID_EVENT_ID,
            "Use track or events.sign to mint ULID-shaped IDs.",
        )
    valid_name(value["name"])
    if "at" in value:
        valid_time(value["at"])
    if "properties" in value:
        valid_properties(value["properties"])


def _versioned(value: Any) -> None:
    if json_safe_integer(value["eventsVersion"]) != v.PRODUCT_EVENTS_VERSION or not isinstance(
        value["events"], list
    ):
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Use eventsVersion 1 and an events array.")


def _each_event(events: list[Any], count: int, *, batch: bool) -> None:
    if len(events) > count:
        fail(
            v.ProductEventErrorCode.TOO_MANY_EVENTS,
            f"Split into batches of at most {count} events.",
        )
    for event in events:
        validate_event(event, batch=batch)


def validate_reported_events(value: Any) -> None:
    """Check the events of one report call: version 1 and at least one event."""
    exact(value, {"eventsVersion", "events"}, set())
    _versioned(value)
    if not value["events"]:
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Send at least one event.")
    _each_event(value["events"], v.PRODUCT_EVENT_REPORT_COUNT, batch=False)


def validate_batch(value: Any) -> None:
    """Check a signed batch of events, with the costs it may carry."""
    exact(value, {"eventsVersion", "events", "issuedAt"}, {v.COSTS, v.COSTS_VERSION})
    if (v.COSTS in value) != (v.COSTS_VERSION in value):
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Supply costs and costsVersion together.")
    if v.COSTS in value:
        if json_safe_integer(value[v.COSTS_VERSION]) != v.PRODUCT_COSTS_VERSION:
            fail(v.ProductEventErrorCode.INVALID_BATCH, "Use costsVersion 1.")
        validate_cost_array(value[v.COSTS], v.PRODUCT_COST_BATCH_COUNT, batch=True)
    _versioned(value)
    valid_time(value["issuedAt"])
    _each_event(value["events"], v.PRODUCT_EVENT_BATCH_COUNT, batch=True)
    ceiling = v.PRODUCT_EVENT_BATCH_BYTES
    if size(value) > ceiling:
        fail(v.ProductEventErrorCode.EVENTS_TOO_LARGE, f"Split events to fit {ceiling} JSON bytes.")


def validate_response(value: Any) -> None:
    exact(value, {"accepted", "rejected", "quarantined"}, {v.COSTS})
    if v.COSTS in value:
        costs = value[v.COSTS]
        exact(costs, {v.ACCEPTED, v.REJECTED}, set())
        valid_time(costs[v.ACCEPTED])
        if not isinstance(costs[v.REJECTED], list):
            fail(v.ProductEventErrorCode.INVALID_BATCH, "Expected rejected costs array.")
        for item in costs[v.REJECTED]:
            exact(item, {v.INDEX, v.CODE, v.MESSAGE}, set())
            valid_time(item[v.INDEX])
            if (
                not isinstance(item[v.CODE], str)
                or item[v.CODE] not in set(v.ProductCostErrorCode)
                or not isinstance(item[v.MESSAGE], str)
            ):
                fail(
                    v.ProductEventErrorCode.INVALID_BATCH, "Invalid cost rejection code or message."
                )
    valid_time(value["accepted"])
    valid_time(value["quarantined"])
    if not isinstance(value["rejected"], list):
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Expected a rejected array.")
    for item in value["rejected"]:
        exact(item, {"index", "code", "message"}, set())
        valid_time(item["index"])
        if (
            not isinstance(item["code"], str)
            or item["code"] not in set(v.ProductEventErrorCode)
            or not isinstance(item["message"], str)
        ):
            fail(
                v.ProductEventErrorCode.INVALID_BATCH,
                "Expected a documented rejection code and message.",
            )


def derive_product_event_id(name: str, dedupe_key: str) -> str:
    """Derive a stable event ID for retries without Unicode normalization."""
    valid_name(name)
    if not isinstance(dedupe_key, str):
        fail(v.ProductEventErrorCode.INVALID_EVENT_ID, "Reuse a string dedupe_key for retries.")
    return derive_product_analytics_id(v.PRODUCT_EVENT_ID_DOMAIN, name, dedupe_key)


def _customer_key(customer: str | None, dedupe_key: str) -> str:
    """Return what an event id is derived from: the customer's own key.

    The same key for two customers names two events, so the id is derived from
    the customer's subscriber id, a line feed (U+000A) and the key.
    """
    # A key that is not text is left for the derivation to refuse.
    if customer is None or not isinstance(dedupe_key, str):
        return dedupe_key
    return f"{customer}\n{dedupe_key}"


class EventFactory(MonotonicIdFactory):
    """ULID state owned by one request or batch, protected by its caller.

    ``customer`` is the subscriber id the tracked events are about. ``track``
    passes it, on a request and with none, so a dedupe key is that customer's
    own. A signed batch names a customer on each event and passes none.
    """

    def __init__(self, customer: str | None = None) -> None:
        super().__init__()
        self._customer = customer

    def create(
        self,
        name: str,
        properties: Properties | None = None,
        *,
        dedupe_key: str | None = None,
        at: int | None = None,
    ) -> dict[str, Any]:
        """Validate and snapshot one event."""
        valid_name(name)
        event: dict[str, Any] = {"name": name}
        if properties is not None:
            valid_properties(properties)
        if at is not None:
            valid_time(at)
            event["at"] = at
        # Every SDK writes an event's keys in one order: id, name, at, properties.
        if properties is not None:
            event["properties"] = dict(properties)
        # An empty key is no key: the event gets an id of its own.
        if dedupe_key is not None and dedupe_key != "":
            event_id = derive_product_event_id(name, _customer_key(self._customer, dedupe_key))
        else:
            try:
                event_id = self.next_id()
            except OverflowError:
                fail(
                    v.ProductEventErrorCode.INVALID_EVENT_ID,
                    "ULID exhausted; retry after clock advances.",
                )
        return {"id": event_id, **event}


def usage_signing_seed(secret_key: str) -> bytes:
    """Derive the usage Ed25519 seed with HKDF-SHA256 and empty salt."""
    prk = hmac.new(b"", secret_key.encode(), hashlib.sha256).digest()
    return hmac.new(prk, v.USAGE_SIGNING_INFO + b"\x01", hashlib.sha256).digest()


@dataclass(frozen=True)
class SignedProductEventsBatch:
    """Exact retryable request bytes and public signing headers; contains no secret."""

    body: str
    headers: Mapping[str, str]
    path: str = v.PRODUCT_EVENTS_PATH
    method: str = v.PRODUCT_EVENTS_METHOD


def sign_body(body: str, *, secret_key: str) -> SignedProductEventsBatch:
    """Sign an already serialized batch without changing its bytes."""
    validate_batch(loads_strict(body))
    if not isinstance(secret_key, str) or not secret_key:
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Provide a nonempty secret_key in code.")
    key = Ed25519PrivateKey.from_private_bytes(usage_signing_seed(secret_key))
    signature = key.sign((v.PRODUCT_EVENTS_SIGNING_DOMAIN + body).encode())
    return SignedProductEventsBatch(
        body,
        {
            v.PRODUCT_EVENTS_KEY_ID: hashlib.sha256(secret_key.encode()).hexdigest(),
            v.PRODUCT_EVENTS_SIGNATURE: encode_base64url(signature),
            v.PRODUCT_EVENTS_CONTENT_TYPE: v.PRODUCT_EVENTS_JSON,
        },
    )


def sign(
    inputs: Sequence[Mapping[str, Any]],
    *,
    secret_key: str,
    now: int | None = None,
    costs: Sequence[Mapping[str, Any]] | None = None,
) -> SignedProductEventsBatch:
    """Purely build and sign a batch; each input requires an explicit customer."""
    if not isinstance(inputs, (list, tuple)):
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Pass a sequence of event inputs.")
    if len(inputs) > v.PRODUCT_EVENT_BATCH_COUNT:
        fail(v.ProductEventErrorCode.TOO_MANY_EVENTS, "Split batches into at most 500 events.")
    if now is None:
        now = time.time_ns() // 1_000_000
    valid_time(now)
    factory = EventFactory()
    result = []
    for item in inputs:
        exact(item, set(), {"name", "customer", "properties", "at", "dedupe_key"})
        event = factory.create(
            item.get("name", ""),
            item.get("properties"),
            dedupe_key=item.get("dedupe_key"),
            at=item.get("at"),
        )
        event["customer"] = item.get("customer")
        result.append(event)
    body = {"eventsVersion": v.PRODUCT_EVENTS_VERSION, "events": result, "issuedAt": now}
    if costs is not None:
        if not isinstance(costs, (list, tuple)):
            fail(
                v.ProductEventErrorCode.INVALID_BATCH, "Supply costs as a sequence of cost inputs."
            )
        create_cost = CostFactory()
        batch_costs = []
        for item in costs:
            exact(
                item,
                set(),
                {
                    v.CATEGORY,
                    v.CUSTOMER,
                    v.REQUEST_ID_INPUT,
                    v.PROVIDER,
                    v.MODEL,
                    v.QUANTITIES,
                    v.AMOUNT,
                    v.CURRENCY,
                    v.AT,
                    v.DEDUPE_KEY,
                },
            )
            cost = create_cost.create(
                item.get(v.CATEGORY, ""),
                provider=item.get(v.PROVIDER),
                model=item.get(v.MODEL),
                quantities=item.get(v.QUANTITIES),
                amount=item.get(v.AMOUNT),
                currency=item.get(v.CURRENCY),
                at=item.get(v.AT),
                dedupe_key=item.get(v.DEDUPE_KEY),
            )
            cost[v.CUSTOMER] = item.get(v.CUSTOMER)
            if v.REQUEST_ID_INPUT in item:
                cost[v.REQUEST_ID] = item[v.REQUEST_ID_INPUT]
            batch_costs.append(cost)
        body[v.COSTS_VERSION] = v.PRODUCT_COSTS_VERSION
        body[v.COSTS] = batch_costs
    return sign_body(compact(body), secret_key=secret_key)


def send(
    batch: SignedProductEventsBatch, *, gateway_url: str, http_client: HTTPClient | None = None
) -> dict[str, Any]:
    """POST unchanged signed bytes to the gateway supplied in code and parse its 202."""
    if batch.path != v.PRODUCT_EVENTS_PATH or batch.method != v.PRODUCT_EVENTS_METHOD:
        fail(v.ProductEventErrorCode.INVALID_BATCH, "Send the unchanged result of events.sign.")
    transport = None
    if http_client is None:
        transport = PooledTransport()
        http_client = transport
    try:
        response = http_client(
            HTTPRequest(
                method=batch.method,
                url=gateway_url.rstrip("/") + batch.path,
                headers=batch.headers,
                body=batch.body.encode(),
            )
        )
    finally:
        if transport is not None:
            transport.close()
    if response.status != 202:
        fail(
            v.ProductEventErrorCode.INVALID_BATCH,
            f"Batch HTTP {response.status}; inspect response before retrying the signed bytes.",
        )
    try:
        value = loads_strict(response.body)
    except (ValueError, UnicodeError) as error:
        raise ProductEventError(
            v.ProductEventErrorCode.INVALID_BATCH, "Expected a JSON acceptance response."
        ) from error
    validate_response(value)
    return dict(value)
