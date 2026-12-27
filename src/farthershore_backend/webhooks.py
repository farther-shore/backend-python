"""Platform webhooks: event types, the delivery store, and manual verification.

The middleware answers ``POST /_fs/webhooks`` and calls the handlers
registered with :meth:`farthershore_backend.Client.on`. This module holds the
types those handlers receive::

    from farthershore_backend.webhooks import (
        SubscriptionCreatedData,
        WebhookEvent,
        WebhookEventType,
    )

    @fs.on(WebhookEventType.SUBSCRIPTION_CREATED)
    def provision(event: WebhookEvent[SubscriptionCreatedData]) -> None:
        create_workspace(event.data["subscriptionId"])

Every key of an event's data is optional: check before you rely on one.
"""

from __future__ import annotations

from typing import TypedDict

from ._errors import WebhookVerificationError
from ._vocabulary import (
    WebhookClaimState,
    WebhookEventType,
    WebhookOutcome,
    WebhookVerificationReason,
)
from ._webhook_events import WebhookEvent
from ._webhook_signing import WebhookDelivery, verify_webhook
from ._webhook_store import WebhookClaim, WebhookRejection, WebhookResponse, WebhookStore

__all__ = [
    "BalanceData",
    "CustomerCreatedData",
    "CustomerDeletedData",
    "CustomerMemberData",
    "EntitlementChangedData",
    "PaymentData",
    "SubscriptionCanceledData",
    "SubscriptionCreatedData",
    "SubscriptionUpdatedData",
    "UsageThresholdReachedData",
    "WebhookClaim",
    "WebhookClaimState",
    "WebhookDelivery",
    "WebhookEvent",
    "WebhookEventType",
    "WebhookOutcome",
    "WebhookRejection",
    "WebhookResponse",
    "WebhookStore",
    "WebhookTestData",
    "WebhookVerificationError",
    "WebhookVerificationReason",
    "verify_webhook",
]


class SubscriptionCreatedData(TypedDict, total=False):
    """Data of ``subscription.created``."""

    subscriptionId: str
    compiledPlanId: str | None


class SubscriptionUpdatedData(TypedDict, total=False):
    """Data of ``subscription.updated``."""

    subscriptionId: str
    reason: str
    lifecycle: str
    compiledPlanId: str | None


class SubscriptionCanceledData(TypedDict, total=False):
    """Data of ``subscription.canceled``."""

    subscriptionId: str
    reason: str
    lifecycle: str


class PaymentData(TypedDict, total=False):
    """Data of ``payment.succeeded`` and ``payment.failed``."""

    subscriptionId: str
    invoiceId: str
    amount: float | None
    currency: str | None
    reason: str


class EntitlementChangedData(TypedDict, total=False):
    """Data of ``entitlement.changed``."""

    compiledPlanId: str
    lineageId: str | None
    status: str


class UsageThresholdReachedData(TypedDict, total=False):
    """Data of ``usage.threshold_reached``."""

    subscriptionId: str
    subscriberId: str
    limitId: str
    threshold: str
    windowStartMs: float
    windowEndMs: float


class BalanceData(TypedDict, total=False):
    """Data of ``balance.low`` and ``balance.exhausted``."""

    customerId: str
    unitKind: str
    unitCode: str
    unitName: str
    available: str
    threshold: str
    occurredAt: str


class CustomerCreatedData(TypedDict, total=False):
    """Data of ``customer.created``."""

    customerId: str
    email: str | None
    createdAt: str


class CustomerDeletedData(TypedDict, total=False):
    """Data of ``customer.deleted``."""

    customerId: str
    email: str | None
    deletedAt: str


class CustomerMemberData(TypedDict, total=False):
    """Data of ``customer.member.added``, ``.updated`` and ``.removed``."""

    customerId: str
    memberId: str
    email: str | None
    role: str
    roles: list[str]
    permissions: list[str]
    revision: float
    addedAt: str
    updatedAt: str
    removedAt: str


class WebhookTestData(TypedDict, total=False):
    """Data of ``webhook.test``, the delivery sent when you test an endpoint."""

    businessId: str
    sentAt: str
