"""Campus authentication providers."""

from .base import CampusProvider, ProviderContext, ProviderStatus
from .fudan import FudanProvider
from .manual import ManualProvider
from .registry import get_provider, list_providers

__all__ = [
    "CampusProvider",
    "FudanProvider",
    "ManualProvider",
    "ProviderContext",
    "ProviderStatus",
    "get_provider",
    "list_providers",
]
