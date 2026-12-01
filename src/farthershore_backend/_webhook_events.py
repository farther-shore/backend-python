"""The envelope of a platform webhook event, and what each event carries."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeVar

from ._platform import Environment, EnvironmentKind
from ._values import Value


class EventType(Value):
    """A platform webhook event type."""

    SUBSCRIPTION_CREATED = "subscription.created"
    SUBSCRIPTION_UPDATED = "subscription.updated"
    SUBSCRIPTION_CANCELED = "subscription.canceled"
    PAYMENT_SUCCEEDED = "payment.succeeded"
    PAYMENT_FAILED = "payment.failed"
    ENTITLEMENT_CHANGED = "entitlement.changed"
    USAGE_THRESHOLD_REACHED = "usage.threshold_reached"
    BALANCE_LOW = "balance.low"
    BALANCE_EXHAUSTED = "balance.exhausted"
    CUSTOMER_CREATED = "customer.created"
    CUSTOMER_DELETED = "customer.deleted"
    CUSTOMER_MEMBER_ADDED = "customer.member.added"
    CUSTOMER_MEMBER_UPDATED = "customer.member.updated"
    CUSTOMER_MEMBER_REMOVED = "customer.member.removed"
    WEBHOOK_TEST = "webhook.test"
    """Sent when a test delivery is requested."""


TEST_EVENT = EventType.WEBHOOK_TEST

_BALANCE_FIELDS = {
    "customerId": "string",
    "unitKind": "string",
    "unitCode": "string",
    "unitName": "string",
    "available": "string",
    "threshold": "string",
    "occurredAt": "string",
}
_MEMBER_FIELDS = {
    "customerId": "string",
    "memberId": "string",
    "email": "string|null",
    "role": "string",
    "roles": "string[]",
    "permissions": "string[]",
    "revision": "number",
}
_PAYMENT_FIELDS = {
    "subscriptionId": "string",
    "invoiceId": "string",
    "amount": "number|null",
    "currency": "string|null",
    "reason": "string",
}

# The typed keys of each event's data. A key may be absent; when present it
# must have this type.
DATA_FIELDS: dict[str, dict[str, str]] = {
    "subscription.created": {"subscriptionId": "string", "compiledPlanId": "string|null"},
    "subscription.updated": {
        "subscriptionId": "string",
        "reason": "string",
        "lifecycle": "string",
        "compiledPlanId": "string|null",
    },
    "subscription.canceled": {
        "subscriptionId": "string",
        "reason": "string",
        "lifecycle": "string",
    },
    "payment.succeeded": _PAYMENT_FIELDS,
    "payment.failed": _PAYMENT_FIELDS,
    "entitlement.changed": {
        "compiledPlanId": "string",
        "lineageId": "string|null",
        "status": "string",
    },
    "usage.threshold_reached": {
        "subscriptionId": "string",
        "subscriberId": "string",
        "limitId": "string",
        "threshold": "string",
        "windowStartMs": "number",
        "windowEndMs": "number",
    },
    "balance.low": _BALANCE_FIELDS,
    "balance.exhausted": _BALANCE_FIELDS,
    "customer.created": {"customerId": "string", "email": "string|null", "createdAt": "string"},
    "customer.deleted": {"customerId": "string", "email": "string|null", "deletedAt": "string"},
    "customer.member.added": {**_MEMBER_FIELDS, "addedAt": "string"},
    "customer.member.updated": {**_MEMBER_FIELDS, "updatedAt": "string"},
    "customer.member.removed": {**_MEMBER_FIELDS, "removedAt": "string"},
}


DataT = TypeVar("DataT", bound=Mapping[str, Any])


@dataclass(frozen=True)
class WebhookEvent(Generic[DataT]):
    """A platform event delivered to a handler.

    Attributes:
        id: The delivery id. It is the same on every retry and redelivery of
            one event: store it with the effect your handler writes, and skip
            an id you have already applied.
        type: The event type, such as ``"subscription.created"``.
        created_at: When the event happened, as an ISO-8601 string.
        business_id: The business the event belongs to.
        environment: The environment the event happened in.
        data: The event's payload.
        signed_at: When this delivery attempt was signed.
    """

    id: str
    type: str
    created_at: str
    business_id: str
    environment: Environment
    data: DataT
    signed_at: datetime


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _field_ok(kind: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "number":
        return _is_number(value)
    if kind == "string|null":
        return value is None or isinstance(value, str)
    if kind == "string[]":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    return value is None or _is_number(value)


def parse_label(raw: Any) -> Environment | None:
    if not isinstance(raw, dict) or set(raw) != {"id", "slug", "name", "kind", "branch"}:
        return None
    identifier, slug, name, kind, branch = (
        raw["id"],
        raw["slug"],
        raw["name"],
        raw["kind"],
        raw["branch"],
    )
    if (
        not (identifier is None or isinstance(identifier, str))
        or not (isinstance(slug, str) and slug)
        or not (isinstance(name, str) and name)
        or kind not in ("production", "preview")
        or not (branch is None or isinstance(branch, str))
        or (kind == "production") != (identifier is None)
    ):
        return None
    return Environment(
        id=identifier, slug=slug, name=name, kind=EnvironmentKind(kind), branch=branch
    )


def _well_formed_label(envelope: dict[str, Any]) -> bool:
    label = envelope.get("environment")
    return (
        isinstance(label, dict)
        and "branch" in label
        and label.get("id", "") == envelope["environmentId"]
        and parse_label({key: label.get(key) for key in ("id", "slug", "name", "kind", "branch")})
        is not None
    )


def _well_formed_time(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def envelope_valid(envelope: dict[str, Any]) -> bool:
    """Check a known-type envelope carries what a handler is promised."""
    business_id, data = envelope.get("businessId"), envelope.get("data")
    if (
        not _well_formed_time(envelope.get("createdAt"))
        or not isinstance(business_id, str)
        or not business_id
        or "environmentId" not in envelope
        or not (envelope["environmentId"] is None or isinstance(envelope["environmentId"], str))
        or not isinstance(data, dict)
        or not _well_formed_label(envelope)
    ):
        return False
    if envelope["type"] == TEST_EVENT:
        return isinstance(data.get("businessId"), str) and isinstance(data.get("sentAt"), str)
    return all(
        key not in data or _field_ok(kind, data[key])
        for key, kind in DATA_FIELDS[envelope["type"]].items()
    )
