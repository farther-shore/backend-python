"""Registering webhook handlers on a client, typed by event type."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, TypeVar, Union, overload

from ._vocabulary import WebhookEventType
from ._webhook_events import WebhookEvent
from ._webhooks import Receiver, WebhookHandler
from .webhooks import (
    BalanceData,
    CustomerCreatedData,
    CustomerDeletedData,
    CustomerMemberData,
    EntitlementChangedData,
    PaymentData,
    SubscriptionCanceledData,
    SubscriptionCreatedData,
    SubscriptionUpdatedData,
    UsageThresholdReachedData,
    WebhookTestData,
)

_Data = TypeVar("_Data", bound=Mapping[str, Any])
_Handler = Callable[[WebhookEvent[_Data]], Union[Awaitable[None], None]]
_Registrar = Callable[[_Handler[_Data]], _Handler[_Data]]


class WebhookHandlers:
    """The part of :class:`Client` that registers webhook handlers."""

    _webhooks: Receiver

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.SUBSCRIPTION_CREATED]
    ) -> _Registrar[SubscriptionCreatedData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.SUBSCRIPTION_UPDATED]
    ) -> _Registrar[SubscriptionUpdatedData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.SUBSCRIPTION_CANCELED]
    ) -> _Registrar[SubscriptionCanceledData]: ...

    @overload
    def on(
        self,
        event_type: Literal[WebhookEventType.PAYMENT_SUCCEEDED, WebhookEventType.PAYMENT_FAILED],
    ) -> _Registrar[PaymentData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.ENTITLEMENT_CHANGED]
    ) -> _Registrar[EntitlementChangedData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.USAGE_THRESHOLD_REACHED]
    ) -> _Registrar[UsageThresholdReachedData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.BALANCE_LOW, WebhookEventType.BALANCE_EXHAUSTED]
    ) -> _Registrar[BalanceData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.CUSTOMER_CREATED]
    ) -> _Registrar[CustomerCreatedData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.CUSTOMER_DELETED]
    ) -> _Registrar[CustomerDeletedData]: ...

    @overload
    def on(
        self,
        event_type: Literal[
            WebhookEventType.CUSTOMER_MEMBER_ADDED,
            WebhookEventType.CUSTOMER_MEMBER_UPDATED,
            WebhookEventType.CUSTOMER_MEMBER_REMOVED,
        ],
    ) -> _Registrar[CustomerMemberData]: ...

    @overload
    def on(
        self, event_type: Literal[WebhookEventType.WEBHOOK_TEST]
    ) -> _Registrar[WebhookTestData]: ...

    def on(self, event_type: WebhookEventType) -> Any:
        """Register a handler for a platform webhook event.

        The middleware answers ``POST /_fs/webhooks`` itself. It verifies
        each delivery, then calls the handler registered for its type::

            @fs.on(WebhookEventType.SUBSCRIPTION_CREATED)
            def provision(event: WebhookEvent[SubscriptionCreatedData]) -> None:
                ...

        For a known event type, ``event.data`` is typed; see
        :mod:`farthershore_backend.webhooks`.

        A handler may be a plain function or a coroutine function. If it
        raises, the delivery is answered with 500 and the platform retries.
        The platform delivers at least once, so make the handler safe to
        repeat on ``event.id``.
        """
        if not isinstance(event_type, WebhookEventType):
            raise TypeError(
                "event_type must be a WebhookEventType, such as "
                "WebhookEventType.SUBSCRIPTION_CREATED"
            )

        def register(handler: WebhookHandler) -> WebhookHandler:
            self._webhooks.handlers[event_type] = handler
            return handler

        return register

    def on_unknown(self, handler: WebhookHandler) -> WebhookHandler:
        """Register a handler for event types this SDK version does not know.

        Such an event is always acknowledged, whatever the handler does.
        """
        self._webhooks.on_unknown = handler
        return handler
