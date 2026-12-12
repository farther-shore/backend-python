"""Builder cost statements for unit economics, separate from usage."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, NoReturn

from . import _vocabulary as v
from ._errors import FartherShoreError
from ._product_analytics_id import (
    MonotonicIdFactory,
    chars,
    derive_product_analytics_id,
    size,
)

Quantities = Mapping[str, int | float]
MAX_SAFE_INTEGER = 2**53 - 1


class ProductCostError(FartherShoreError, ValueError):
    """A cost failure with a contract code and an actionable message."""

    def __init__(self, code: v.ProductCostErrorCode, message: str) -> None:
        super().__init__(code, message)


def fail(code: v.ProductCostErrorCode, message: str) -> NoReturn:
    raise ProductCostError(code, message)


def valid_category(value: Any) -> None:
    if (
        not isinstance(value, str)
        or chars(value) > v.PRODUCT_COST_CATEGORY_CHARS
        or not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*", value)
    ):
        fail(
            v.ProductCostErrorCode.INVALID_COST_CATEGORY,
            "Cost category must use lowercase dotted segments, at most 64 UTF-16 characters; "
            "for example inference.tokens.",
        )


def cost_amount_micros(amount: str) -> int:
    """Convert a decimal string to safe integer micros with exact integer arithmetic."""
    if not isinstance(amount, str) or not re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]{1,6})?", amount):
        fail(
            v.ProductCostErrorCode.INVALID_COST_AMOUNT,
            "Cost amount must be a nonnegative decimal string with at most six fractional digits.",
        )
    whole, _, fraction = amount.partition(".")
    # Reject huge inputs before int() can exceed Python's decimal conversion limit.
    if len(whole) > 10:
        fail(
            v.ProductCostErrorCode.INVALID_COST_AMOUNT,
            "Cost amount in micros must fit in a safe integer; split larger costs.",
        )
    micros = int(whole) * 1_000_000 + int(fraction.ljust(6, "0"))
    if micros > MAX_SAFE_INTEGER:
        fail(
            v.ProductCostErrorCode.INVALID_COST_AMOUNT,
            "Cost amount in micros must fit in a safe integer; split larger costs.",
        )
    return micros


def cost_pricing_basis(cost: Mapping[str, Any]) -> str:
    """Name the declared amount and sorted quantity slots."""
    parts = []
    if v.AMOUNT in cost:
        parts.append(v.COST_PRICING_REPORTED)
    if v.QUANTITIES in cost:
        parts.append(v.COST_PRICING_QUANTITIES_PREFIX + ",".join(sorted(cost[v.QUANTITIES])))
    return ";".join(parts)


def cost_quantity_slots(cost: Mapping[str, Any]) -> tuple[int | float | None, ...]:
    """Return sorted quantity values padded to four nullable slots."""
    quantities = cost.get(v.QUANTITIES, {})
    values = [quantities[key] for key in sorted(quantities)]
    return tuple(
        values[: v.PRODUCT_COST_QUANTITY_COUNT]
        + [None] * (v.PRODUCT_COST_QUANTITY_COUNT - len(values))
    )


def finite_nonnegative(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def valid_quantities(value: Any) -> None:
    if not isinstance(value, dict) or not 1 <= len(value) <= v.PRODUCT_COST_QUANTITY_COUNT:
        fail(
            v.ProductCostErrorCode.INVALID_COST_QUANTITY,
            "Supply one to four named cost quantities.",
        )
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or chars(key) > v.PRODUCT_COST_QUANTITY_KEY_CHARS
            or not re.fullmatch(r"[a-z][a-z0-9_]*", key)
            or not finite_nonnegative(item)
        ):
            fail(
                v.ProductCostErrorCode.INVALID_COST_QUANTITY,
                "Cost quantities require lowercase snake_case keys and finite nonnegative values.",
            )


def valid_labels(value: dict[str, Any]) -> None:
    for key in (v.PROVIDER, v.MODEL):
        if key in value:
            item = value[key]
            if (
                not isinstance(item, str)
                or not item
                or item.strip(v.PRODUCT_EVENT_WHITESPACE) != item
                or chars(item)
                > {v.PROVIDER: v.PRODUCT_COST_PROVIDER_CHARS, v.MODEL: v.PRODUCT_COST_MODEL_CHARS}[
                    key
                ]
            ):
                fail(
                    v.ProductCostErrorCode.INVALID_BATCH,
                    "Cost provider and model must be nonempty trimmed strings, "
                    "at most 128 UTF-16 characters.",
                )


def json_safe_integer(value: Any) -> int | None:
    """Read a JSON number using the platform's binary64 safe-integer semantics."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or not number.is_integer() or not 0 <= number <= MAX_SAFE_INTEGER:
        return None
    return int(number)


def valid_time(value: Any) -> None:
    if json_safe_integer(value) is None:
        fail(
            v.ProductCostErrorCode.INVALID_COST_TIME,
            "Cost time must be a nonnegative safe integer in epoch milliseconds.",
        )


def valid_customer(value: dict[str, Any]) -> None:
    customer = value.get(v.CUSTOMER)
    if (
        not isinstance(customer, str)
        or not customer
        or customer.strip(v.PRODUCT_EVENT_WHITESPACE) != customer
    ):
        fail(
            v.ProductCostErrorCode.MISSING_CUSTOMER,
            "Batch costs require a nonempty trimmed customer subscriber ID.",
        )
    if v.REQUEST_ID in value and (
        not isinstance(value[v.REQUEST_ID], str)
        or chars(value[v.REQUEST_ID]) > v.PRODUCT_COST_REQUEST_ID_CHARS
    ):
        fail(
            v.ProductCostErrorCode.INVALID_BATCH,
            "Cost requestId must be a string of at most 128 UTF-16 characters.",
        )


def validate_cost(value: Any, *, batch: bool = False) -> None:
    """Validate one strict in-band or customer-scoped batch cost."""
    keys = {v.ID, v.CATEGORY, v.PROVIDER, v.MODEL, v.QUANTITIES, v.AMOUNT, v.CURRENCY, v.AT}
    if batch:
        keys.update((v.CUSTOMER, v.REQUEST_ID))
    if not isinstance(value, dict) or value.keys() - keys:
        fail(v.ProductCostErrorCode.INVALID_BATCH, "Use only the documented cost fields.")
    identifier = value.get(v.ID)
    if not isinstance(identifier, str) or not re.fullmatch(
        r"[0-7][0-9A-HJKMNP-TV-Z]{25}", identifier
    ):
        fail(
            v.ProductCostErrorCode.INVALID_COST_ID,
            "Cost id must have ULID shape; use cost() or events.sign() to generate it.",
        )
    valid_category(value.get(v.CATEGORY))
    valid_labels(value)
    if v.AT in value:
        valid_time(value[v.AT])
    if v.QUANTITIES in value:
        valid_quantities(value[v.QUANTITIES])
    if v.AMOUNT in value:
        cost_amount_micros(value[v.AMOUNT])
    currency = value.get(v.CURRENCY)
    if ((v.AMOUNT in value) != (v.CURRENCY in value)) or (
        v.CURRENCY in value
        and (not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency))
    ):
        fail(
            v.ProductCostErrorCode.INVALID_COST_CURRENCY,
            "Supply a three-letter uppercase currency exactly when supplying an amount.",
        )
    if v.AMOUNT not in value and v.QUANTITIES not in value:
        fail(
            v.ProductCostErrorCode.INVALID_COST_QUANTITY,
            "Supply quantities, an amount with currency, or both.",
        )
    if batch:
        valid_customer(value)


def validate_cost_array(value: Any, count: int, *, batch: bool = False) -> None:
    """Validate each cost and its lane's independent count limit."""
    if not isinstance(value, list):
        fail(v.ProductCostErrorCode.INVALID_BATCH, "Supply a costs array.")
    if len(value) > count:
        fail(
            v.ProductCostErrorCode.TOO_MANY_COSTS,
            f"At most {count} costs are allowed; split costs into smaller signed batches.",
        )
    for cost in value:
        validate_cost(cost, batch=batch)


def validate_in_band_costs(costs: Any) -> None:
    """Apply the independent response count and serialized UTF-8 byte ceilings."""
    validate_cost_array(costs, v.PRODUCT_COST_IN_BAND_COUNT)
    if size(costs) > v.PRODUCT_COST_IN_BAND_BYTES:
        fail(
            v.ProductCostErrorCode.COSTS_TOO_LARGE,
            "Response costs exceed 4096 serialized UTF-8 bytes; "
            "send a separate signed batch instead.",
        )


def validate_envelope(value: Any) -> None:
    """Validate the strict costsVersion 1 response envelope."""
    if (
        not isinstance(value, dict)
        or value.keys() != {v.COSTS_VERSION, v.COSTS}
        or json_safe_integer(value[v.COSTS_VERSION]) != v.PRODUCT_COSTS_VERSION
    ):
        fail(v.ProductCostErrorCode.INVALID_BATCH, "Use costsVersion 1 and a costs array.")
    validate_in_band_costs(value[v.COSTS])


def derive_product_cost_id(category: str, dedupe_key: str) -> str:
    """Derive a stable cost ID in its separate domain without Unicode normalization."""
    valid_category(category)
    if not isinstance(dedupe_key, str):
        fail(
            v.ProductCostErrorCode.INVALID_COST_ID,
            "dedupe_key must be a string; reuse the same key for retries.",
        )
    return derive_product_analytics_id(v.PRODUCT_COST_ID_DOMAIN, category, dedupe_key)


class CostFactory(MonotonicIdFactory):
    """Validate and snapshot costs with IDs scoped to one request or batch."""

    def create(
        self,
        category: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        quantities: Quantities | None = None,
        amount: str | None = None,
        currency: str | None = None,
        at: int | None = None,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        """Validate one cost before allocating its ID or retaining caller data."""
        cost: dict[str, Any] = {v.ID: "00000000000000000000000000", v.CATEGORY: category}
        for key, item in (
            (v.PROVIDER, provider),
            (v.MODEL, model),
            (v.QUANTITIES, quantities),
            (v.AMOUNT, amount),
            (v.CURRENCY, currency),
            (v.AT, at),
        ):
            if item is not None:
                cost[key] = item
        if isinstance(quantities, Mapping):
            cost[v.QUANTITIES] = dict(quantities)
        validate_cost(cost)
        if dedupe_key is not None:
            cost[v.ID] = derive_product_cost_id(category, dedupe_key)
        else:
            try:
                cost[v.ID] = self.next_id()
            except OverflowError:
                fail(
                    v.ProductCostErrorCode.INVALID_COST_ID,
                    "ULID exhausted; retry after clock advances.",
                )
        return cost
