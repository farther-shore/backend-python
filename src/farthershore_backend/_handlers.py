"""Registering webhook handlers on a client, typed by event type."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, TypeVar, Union, overload

from ._webhook_events import EventType
from ._webhooks import Receiver, WebhookEvent, WebhookHandler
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
        self, event_type: Literal[EventType.SUBSCRIPTION_CREATED]
    ) -> _Registrar[SubscriptionCreatedData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.SUBSCRIPTION_UPDATED]
    ) -> _Registrar[SubscriptionUpdatedData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.SUBSCRIPTION_CANCELED]
    ) -> _Registrar[SubscriptionCanceledData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.PAYMENT_SUCCEEDED, EventType.PAYMENT_FAILED]
    ) -> _Registrar[PaymentData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.ENTITLEMENT_CHANGED]
    ) -> _Registrar[EntitlementChangedData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.USAGE_THRESHOLD_REACHED]
    ) -> _Registrar[UsageThresholdReachedData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.BALANCE_LOW, EventType.BALANCE_EXHAUSTED]
    ) -> _Registrar[BalanceData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.CUSTOMER_CREATED]
    ) -> _Registrar[CustomerCreatedData]: ...

    @overload
    def on(
        self, event_type: Literal[EventType.CUSTOMER_DELETED]
    ) -> _Registrar[CustomerDeletedData]: ...

    @overload
    def on(
        self,
        event_type: Literal[
            EventType.CUSTOMER_MEMBER_ADDED,
            EventType.CUSTOMER_MEMBER_UPDATED,
            EventType.CUSTOMER_MEMBER_REMOVED,
        ],
    ) -> _Registrar[CustomerMemberData]: ...

    @overload
    def on(self, event_type: Literal[EventType.WEBHOOK_TEST]) -> _Registrar[WebhookTestData]: ...

    def on(self, event_type: EventType) -> Any:
        """Register a handler for a platform webhook event.

        The middleware answers ``POST /_fs/webhooks`` itself. It verifies
        each delivery, then calls the handler registered for its type::

            @fs.on(EventType.SUBSCRIPTION_CREATED)
            def provision(event):
                ...

        For a known event type, ``event.data`` is typed; see
        :mod:`farthershore_backend.webhooks`.

        A handler may be a plain function or a coroutine function. If it
        raises, the delivery is answered with 500 and the platform retries.
        The platform delivers at least once, so make the handler safe to
        repeat on ``event.id``.
        """
        if not isinstance(event_type, EventType):
            raise TypeError(
                "event_type must be an EventType, such as EventType.SUBSCRIPTION_CREATED"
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
