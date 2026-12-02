"""What a client can say about itself: its health and its replay protection."""

from __future__ import annotations

from dataclasses import dataclass

from ._vocabulary import ReplayMode


@dataclass(frozen=True)
class HealthReport:
    """The state of a client, for a readiness endpoint or a log line.

    Attributes:
        secret_key: A secret key is configured.
        bootstrap: The configuration has been loaded from the platform.
        verification: Requests can be verified.
        metering: Usage reported after a response can be delivered.
    """

    secret_key: bool
    bootstrap: bool
    verification: bool
    metering: bool


@dataclass(frozen=True)
class ReplayProtection:
    """How far one-time-use enforcement of a signed request reaches.

    A signed request is only valid for about five minutes, in every
    deployment. Inside that window the replay store refuses a second copy.

    Attributes:
        mode: :attr:`ReplayMode.SINGLE_INSTANCE` with the default in-memory
            store, which covers this process only; :attr:`ReplayMode.SHARED`
            with a store you passed.
        cross_replica: Whether a replay is refused by every worker process
            and replica, not just the one that saw the request first.
    """

    mode: ReplayMode
    cross_replica: bool
