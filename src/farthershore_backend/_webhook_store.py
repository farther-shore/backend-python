"""How a webhook delivery is answered, and the store that de-duplicates deliveries."""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ._vocabulary import ErrorCode, WebhookClaimState, WebhookVerificationReason


@dataclass(frozen=True)
class WebhookResponse:
    """The answer to a request for the webhook path."""

    status: int
    body: Mapping[str, Any]
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WebhookRejection:
    """A delivery that was refused before any handler ran.

    Attributes:
        reason: The code the delivery was answered with.
        detail: What exactly was wrong, for logs, when the reason alone does
            not say. For a failed signature it is
            :attr:`WebhookVerificationError.detail`.
    """

    reason: ErrorCode | WebhookVerificationReason
    detail: str | None = None


@dataclass(frozen=True)
class WebhookClaim:
    """The answer of :meth:`WebhookStore.claim`.

    Attributes:
        state: What the store knows about the delivery id.
        token: Identifies a :attr:`WebhookClaimState.FRESH` lease, so a late
            ``settle`` cannot act on a lease that has since been claimed again.
    """

    state: WebhookClaimState
    token: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, WebhookClaimState):
            raise TypeError("state must be a WebhookClaimState")


class WebhookStore(Protocol):
    """Remembers handled webhook deliveries, so a repeat is not handled twice.

    The platform delivers at least once, and the SDK keeps nothing between
    deliveries, so by default every verified delivery runs its handler. Back
    this with your database or Redis and pass it to :class:`Client` to have
    repeats acknowledged without running the handler again, across every
    worker process and replica. Both methods may be plain functions or
    coroutine functions.
    """

    def claim(self, delivery_id: str) -> WebhookClaim | Awaitable[WebhookClaim]:
        """Atomically take the lease on a delivery id, or say why not.

        Give an in-flight lease a short expiry, so the id can be claimed
        again if the process handling it dies.
        """
        ...

    def settle(self, delivery_id: str, token: str, processed: bool) -> Awaitable[None] | None:
        """Resolve a fresh lease, if ``token`` still identifies it.

        With ``processed`` true the id is kept, so later repeats are
        recognised; otherwise the lease is dropped, so the platform's retry
        runs the handler again.
        """
        ...
