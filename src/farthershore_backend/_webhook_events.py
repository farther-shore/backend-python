"""The envelope of a platform webhook event, and what each event carries."""

from __future__ import annotations

import enum
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeVar

from ._platform import Environment
from ._vocabulary import EnvironmentKind, WebhookEventType


class _Field(enum.Enum):
    """The type a key of an event's data must have when it is present."""

    STRING = enum.auto()
    NUMBER = enum.auto()
    STRING_OR_NULL = enum.auto()
    NUMBER_OR_NULL = enum.auto()
    STRINGS = enum.auto()


TEST_EVENT = WebhookEventType.WEBHOOK_TEST

_BALANCE_FIELDS = {
    "customerId": _Field.STRING,
    "unitKind": _Field.STRING,
    "unitCode": _Field.STRING,
    "unitName": _Field.STRING,
    "available": _Field.STRING,
    "threshold": _Field.STRING,
    "occurredAt": _Field.STRING,
}
_MEMBER_FIELDS = {
    "customerId": _Field.STRING,
    "memberId": _Field.STRING,
    "email": _Field.STRING_OR_NULL,
    "role": _Field.STRING,
    "roles": _Field.STRINGS,
    "permissions": _Field.STRINGS,
    "revision": _Field.NUMBER,
}
_PAYMENT_FIELDS = {
    "subscriptionId": _Field.STRING,
    "invoiceId": _Field.STRING,
    "amount": _Field.NUMBER_OR_NULL,
    "currency": _Field.STRING_OR_NULL,
    "reason": _Field.STRING,
}

# The typed keys of each event's data. A key may be absent; when present it
# must have this type.
DATA_FIELDS: dict[WebhookEventType, dict[str, _Field]] = {
    WebhookEventType.SUBSCRIPTION_CREATED: {
        "subscriptionId": _Field.STRING,
        "compiledPlanId": _Field.STRING_OR_NULL,
    },
    WebhookEventType.SUBSCRIPTION_UPDATED: {
        "subscriptionId": _Field.STRING,
        "reason": _Field.STRING,
        "lifecycle": _Field.STRING,
        "compiledPlanId": _Field.STRING_OR_NULL,
    },
    WebhookEventType.SUBSCRIPTION_CANCELED: {
        "subscriptionId": _Field.STRING,
        "reason": _Field.STRING,
        "lifecycle": _Field.STRING,
    },
    WebhookEventType.PAYMENT_SUCCEEDED: _PAYMENT_FIELDS,
    WebhookEventType.PAYMENT_FAILED: _PAYMENT_FIELDS,
    WebhookEventType.ENTITLEMENT_CHANGED: {
        "compiledPlanId": _Field.STRING,
        "lineageId": _Field.STRING_OR_NULL,
        "status": _Field.STRING,
    },
    WebhookEventType.USAGE_THRESHOLD_REACHED: {
        "subscriptionId": _Field.STRING,
        "subscriberId": _Field.STRING,
        "limitId": _Field.STRING,
        "threshold": _Field.STRING,
        "windowStartMs": _Field.NUMBER,
        "windowEndMs": _Field.NUMBER,
    },
    WebhookEventType.BALANCE_LOW: _BALANCE_FIELDS,
    WebhookEventType.BALANCE_EXHAUSTED: _BALANCE_FIELDS,
    WebhookEventType.CUSTOMER_CREATED: {
        "customerId": _Field.STRING,
        "email": _Field.STRING_OR_NULL,
        "createdAt": _Field.STRING,
    },
    WebhookEventType.CUSTOMER_DELETED: {
        "customerId": _Field.STRING,
        "email": _Field.STRING_OR_NULL,
        "deletedAt": _Field.STRING,
    },
    WebhookEventType.CUSTOMER_MEMBER_ADDED: {**_MEMBER_FIELDS, "addedAt": _Field.STRING},
    WebhookEventType.CUSTOMER_MEMBER_UPDATED: {**_MEMBER_FIELDS, "updatedAt": _Field.STRING},
    WebhookEventType.CUSTOMER_MEMBER_REMOVED: {**_MEMBER_FIELDS, "removedAt": _Field.STRING},
}


_ENVIRONMENT_KINDS = frozenset(kind.value for kind in EnvironmentKind)

DataT = TypeVar("DataT", bound=Mapping[str, Any])


@dataclass(frozen=True)
class WebhookEvent(Generic[DataT]):
    """A platform event delivered to a handler.

    Attributes:
        id: The delivery id. It is the same on every retry and redelivery of
            one event: store it with the effect your handler writes, and skip
            an id you have already applied.
        type: The event type, such as
            :attr:`WebhookEventType.SUBSCRIPTION_CREATED`. A plain string
            only for a type newer than this SDK, delivered to
            :meth:`Client.on_unknown`.
        created_at: When the event happened, as an ISO-8601 string.
        business_id: The business the event belongs to.
        environment: The environment the event happened in.
        data: The event's payload.
        signed_at: When this delivery attempt was signed.
    """

    id: str
    type: WebhookEventType | str
    created_at: str
    business_id: str
    environment: Environment
    data: DataT
    signed_at: datetime


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _field_ok(kind: _Field, value: Any) -> bool:
    if kind is _Field.STRING:
        return isinstance(value, str)
    if kind is _Field.NUMBER:
        return _is_number(value)
    if kind is _Field.STRING_OR_NULL:
        return value is None or isinstance(value, str)
    if kind is _Field.STRINGS:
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
        or not isinstance(kind, str)
        or kind not in _ENVIRONMENT_KINDS
        or not (branch is None or isinstance(branch, str))
        or (kind == EnvironmentKind.PRODUCTION) != (identifier is None)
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
