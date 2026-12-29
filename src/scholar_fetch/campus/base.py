"""Interfaces for optional campus authentication providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal

ProviderStatus = Literal["ready", "login_required", "unsupported", "failed"]


@dataclass
class ProviderContext:
    """Inputs shared by campus providers.

    ``channel`` is deliberately typed as ``Any`` so the campus layer does not
    depend on a particular ScholarTool channel implementation.
    """

    channel: Any
    config: dict[str, Any]
    debug: bool = False
    portal_url: str | None = None
    timeout: int | None = None


class CampusProvider(ABC):
    """A campus authentication mechanism selected by configuration."""

    name: str
    requires_credentials: bool = False
    required_tools: tuple[str, ...] = ()

    @abstractmethod
    def status(self, ctx: ProviderContext) -> ProviderStatus:
        """Return the provider's current state without authenticating."""

    @abstractmethod
    def login(self, ctx: ProviderContext) -> dict[str, Any]:
        """Attempt one authentication flow and return a JSON-safe result."""

    @abstractmethod
    def inspect(self, ctx: ProviderContext) -> dict[str, Any]:
        """Inspect the campus login page without submitting credentials."""
