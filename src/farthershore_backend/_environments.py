"""Which environments a client serves, chosen in code when it is created."""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass


class _Kind(enum.Enum):
    PRODUCTION = enum.auto()
    PREVIEW = enum.auto()
    ALL_PREVIEWS = enum.auto()


@dataclass(frozen=True)
class EnvironmentSelector:
    """One environment, or every preview, that a client serves.

    Build one with :class:`Environments` and pass a list of them to
    ``Client(environments=[...])``.
    """

    _kind: _Kind
    _name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self._kind, _Kind):
            raise TypeError("build an environment selector with Environments")
        if self._kind is _Kind.PREVIEW:
            if not isinstance(self._name, str):
                raise TypeError("a preview is named by its slug or id, as a string")
            if not self._name:
                raise ValueError("a preview's slug or id cannot be empty")
        elif self._name is not None:
            raise TypeError("only a preview selector takes a name")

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


class Environments:
    """The selectors for ``Client(environments=[...])``."""

    @staticmethod
    def production() -> EnvironmentSelector:
        """Production, and nothing else."""
        return EnvironmentSelector(_Kind.PRODUCTION)

    @staticmethod
    def preview(name: str) -> EnvironmentSelector:
        """The preview with this slug or id. It never matches production."""
        return EnvironmentSelector(_Kind.PREVIEW, name)

    @staticmethod
    def all_previews() -> EnvironmentSelector:
        """Every preview environment, and not production."""
        return EnvironmentSelector(_Kind.ALL_PREVIEWS)


def narrowing(
    environments: Iterable[EnvironmentSelector] | None,
) -> frozenset[EnvironmentSelector] | None:
    """Validate a client's ``environments`` setting. ``None`` serves every environment."""
    if environments is None:
        return None
    if not isinstance(environments, Iterable):
        raise TypeError("environments must be a list of Environments selectors")
    entries = tuple(environments)
    if not entries:
        raise ValueError("environments must name at least one environment")
    for entry in entries:
        if not isinstance(entry, EnvironmentSelector):
            raise TypeError(
                f"environments takes Environments selectors, not {type(entry).__name__}; use "
                "Environments.production(), Environments.preview(name) or "
                "Environments.all_previews()"
            )
    return frozenset(entries)
