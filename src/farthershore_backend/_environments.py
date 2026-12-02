"""Which environments a client serves, chosen in code when it is created."""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass

from ._errors import ConfigurationError

_HOW_TO_BUILD = (
    "build an environment selector with EnvironmentSelector.production(), "
    "EnvironmentSelector.preview(name) or EnvironmentSelector.all_previews()"
)


class _Kind(enum.Enum):
    PRODUCTION = enum.auto()
    PREVIEW = enum.auto()
    ALL_PREVIEWS = enum.auto()


@dataclass(frozen=True)
class EnvironmentSelector:
    """One environment, or every preview, that a client serves.

    Build one with a class method and pass a list of them to
    ``Client(environments=[...])``::

        Client(environments=[EnvironmentSelector.production()])
        Client(environments=[EnvironmentSelector.preview("checkout-redesign")])
        Client(environments=[EnvironmentSelector.all_previews()])
    """

    _kind: _Kind
    _name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self._kind, _Kind):
            raise ConfigurationError(_HOW_TO_BUILD)
        if self._kind is _Kind.PREVIEW:
            if not isinstance(self._name, str):
                raise ConfigurationError("a preview is named by its slug or id, as a string")
            if not self._name:
                raise ConfigurationError("a preview's slug or id cannot be empty")
        elif self._name is not None:
            raise ConfigurationError("only a preview selector takes a name")

    @classmethod
    def production(cls) -> EnvironmentSelector:
        """Production, and nothing else."""
        return cls(_Kind.PRODUCTION)

    @classmethod
    def preview(cls, name: str) -> EnvironmentSelector:
        """The preview with this slug or id. It never matches production."""
        return cls(_Kind.PREVIEW, name)

    @classmethod
    def all_previews(cls) -> EnvironmentSelector:
        """Every preview environment, and not production."""
        return cls(_Kind.ALL_PREVIEWS)

    def admits(self, environment_id: str | None, slug: str) -> bool:
        """Whether this selector covers the environment with this id and slug.

        Production has the id ``None``. A preview selector never covers
        production, whatever its name.
        """
        if self._kind is _Kind.PRODUCTION:
            return environment_id is None
        if environment_id is None:
            return False
        if self._kind is _Kind.ALL_PREVIEWS:
            return True
        return self._name in (environment_id, slug)


def narrowing(
    environments: Iterable[EnvironmentSelector] | None,
) -> frozenset[EnvironmentSelector] | None:
    """Validate a client's ``environments`` setting. ``None`` serves every environment."""
    if environments is None:
        return None
    if not isinstance(environments, Iterable):
        raise ConfigurationError(f"environments must be a list; {_HOW_TO_BUILD}")
    entries = tuple(environments)
    if not entries:
        raise ConfigurationError("environments must name at least one environment")
    for entry in entries:
        if not isinstance(entry, EnvironmentSelector):
            raise ConfigurationError(
                f"environments takes EnvironmentSelector values, not {type(entry).__name__}; "
                + _HOW_TO_BUILD
            )
    return frozenset(entries)
