"""Download adapter specifications and entry-point discovery."""

from .base import AdapterSpec
from .gcs import GCS_SPEC, GCSAdapterSpec
from .hf import HF_SPEC, HFAdapterSpec
from .registry import (
    BUILTIN_SPECS,
    ENTRY_POINT_GROUP,
    clear_cache,
    get_adapter,
    list_adapters,
    load_adapters,
)

__all__ = [
    "AdapterSpec",
    "BUILTIN_SPECS",
    "ENTRY_POINT_GROUP",
    "GCS_SPEC",
    "GCSAdapterSpec",
    "HF_SPEC",
    "HFAdapterSpec",
    "clear_cache",
    "get_adapter",
    "list_adapters",
    "load_adapters",
]
