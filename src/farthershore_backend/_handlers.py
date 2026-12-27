"""Webhook handlers on a client: registering them, typed by event type, and running them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, TypeVar, Union, overload

from ._vocabulary import WebhookEventType
from ._webhook_events import WebhookEvent
from ._webhooks import Receiver, RejectionObserver, WebhookHandler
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
    WebhookResponse,
    WebhookTestData,
)

_Data = TypeVar("_Data", bound=Mapping[str, Any])
_Handler = Callable[[WebhookEvent[_Data]], Union[Awaitable[None], None]]
_Registrar = Callable[[_Handler[_Data]], _Handler[_Data]]


class WebhookHandlers:
    """The part of :class:`Client` that registers webhook handlers and answers deliveries."""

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

    def on_rejected(self, handler: RejectionObserver) -> RejectionObserver:
        """Register an observer for deliveries refused before any handler ran.

        It receives a :class:`~farthershore_backend.webhooks.WebhookRejection`
        that says why, to log or to count. The answer to the delivery is the
        same whatever the observer does.
        """
        self._webhooks.on_rejected = handler
        return handler

    def on_duplicate(self, handler: WebhookHandler) -> WebhookHandler:
        """Register an observer for repeats the webhook store had already seen.

        It needs a ``webhook_store``: without one, nothing is remembered and
        every delivery runs its handler. The repeat is acknowledged whatever
        the observer does.
        """
        self._webhooks.on_duplicate = handler
        return handler

    def handle_webhook(
        self, method: str, headers: Mapping[str, str], body: bytes | None
    ) -> WebhookResponse:
        """Answer a request for the webhook path.

        The middleware calls it. Call it yourself only when integrating a
        framework that has no adapter. Pass ``None`` for a body larger than
        :data:`farthershore_backend.adapter.WEBHOOK_MAX_BODY_BYTES` that you
        stopped reading.
        """
        return self._webhooks.handle(method, headers, body)

    async def handle_webhook_async(
        self, method: str, headers: Mapping[str, str], body: bytes | None
    ) -> WebhookResponse:
        """Like :meth:`handle_webhook`, without blocking the event loop."""
        return await self._webhooks.handle_async(method, headers, body)
