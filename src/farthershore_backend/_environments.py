"""The one backend and environment a client is for, chosen in code when it is created."""

from __future__ import annotations

from dataclasses import dataclass

from ._errors import ConfigurationError
from ._vocabulary import EnvironmentKind

_PRODUCTION_NAMES = frozenset({EnvironmentKind.PRODUCTION.value, "prod"})
_BACKEND_WILDCARDS = frozenset({"*", "all"})
_ENVIRONMENT_WILDCARDS = frozenset({"*", "all", "all-previews", "non-production"})


def _concrete(name: str, wildcards: frozenset[str]) -> bool:
    return bool(name) and name == name.strip() and name.lower() not in wildcards


@dataclass(frozen=True)
class EnvironmentSelector:
    """The one environment a client serves.

    Build one with :func:`production` or :func:`preview`, and pass it to
    ``Client(environment=...)``.

    Attributes:
        name: The preview's name, slug or id, or ``None`` for production.
    """

    name: str | None

    def __post_init__(self) -> None:
        if self.name is None:
            return
        if (
            not isinstance(self.name, str)
            or not _concrete(self.name, _ENVIRONMENT_WILDCARDS)
            or self.name.lower() in _PRODUCTION_NAMES
        ):
            raise ConfigurationError(
                "a preview needs its own name, slug or id, not a wildcard or production"
            )

    @property
    def target(self) -> str:
        """The name the platform knows the environment by."""
        if self.name is None:
            return EnvironmentKind.PRODUCTION.value
        return self.name

    def selects_kind_of(self, environment_id: str | None) -> bool:
        """Whether both are production, whose id is ``None``, or both are previews."""
        return (self.name is None) == (environment_id is None)

    def selects(self, environment_id: str | None, slug: str, name: str) -> bool:
        """Whether this is the environment with this id, slug and name.

        A preview selector never selects production.
        """
        if not self.selects_kind_of(environment_id):
            return False
        return self.name is None or self.name in (environment_id, slug, name)


def production() -> EnvironmentSelector:
    """Select production, for ``Client(environment=...)``."""
    return EnvironmentSelector(None)


def preview(name: str) -> EnvironmentSelector:
    """Select the preview with this name, slug or id, for ``Client(environment=...)``.

    Raises:
        ConfigurationError: The name is empty, a wildcard or production.
    """
    if name is None:
        raise ConfigurationError("a preview needs its name, slug or id")
    return EnvironmentSelector(name)


def selector_from(value: object) -> EnvironmentSelector | None:
    """Read a client's ``environment`` setting. ``None`` serves every one the key does."""
    if value is None or isinstance(value, EnvironmentSelector):
        return value
    if not isinstance(value, str):
        raise ConfigurationError(
            "environment takes production(), preview(name) or one environment's name, "
            f"not {type(value).__name__}"
        )
    if value in _PRODUCTION_NAMES:
        return production()
    return preview(value)


def check_backend(backend: object, environment: EnvironmentSelector | None) -> str | None:
    """Read a client's ``backend`` setting."""
    if backend is None:
        return None
    if not isinstance(backend, str) or not _concrete(backend, _BACKEND_WILDCARDS):
        raise ConfigurationError("backend must be one backend's slug or id")
    if environment is None:
        raise ConfigurationError(
            "backend needs environment too: pass production(), preview(name) or its name"
        )
    return backend
