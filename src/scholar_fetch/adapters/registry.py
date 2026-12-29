"""Discovery and validation of built-in and external download adapters."""

from __future__ import annotations

import re
from importlib.metadata import entry_points
from typing import Any, cast

from ..errors import ConfigError
from .base import AdapterSpec
from .gcs import GCS_SPEC
from .hf import HF_SPEC

ENTRY_POINT_GROUP = "scholar_fetch.adapters"
RESERVED_NAMES = {
    "status",
    "doctor",
    "auth",
    "tool",
    "docs",
    "verify",
    "config",
    "campus",
    "runtime",
    "quickstart",
    "setup",
    "completion",
    "cache",
    "jobs",
    "apply",
    "batch",
    "hf",
    "gcs",
}
_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")
_MODULE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
BUILTIN_SPECS: dict[str, AdapterSpec] = {
    "hf": HF_SPEC,
    "gcs": GCS_SPEC,
}

_METHODS = (
    "configure_parser",
    "build_job",
    "default_destination",
    "validate_job",
    "describe",
    "module_file",
    "module_mount",
)
_CACHE: dict[str, AdapterSpec] | None = None


def _entry_point_label(entry_point: Any) -> str:
    name = getattr(entry_point, "name", "<unknown>")
    value = getattr(entry_point, "value", "<unknown>")
    return f"{name!r} ({value})"


def _error_detail(error: Exception) -> str:
    detail = str(error)
    return f"{type(error).__name__}: {detail}" if detail else type(error).__name__


def _text(value: Any, field: str, owner: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.isprintable()
        or value.strip() != value
    ):
        raise ConfigError(f"{owner} 字段 {field} 必须是非空且无首尾空白的字符串")
    return value


def _validate_spec(spec: Any, entry_point: str) -> None:
    owner = f"adapter entry point {entry_point!r}"
    name = _text(getattr(spec, "name", None), "name", owner)
    if not _NAME.fullmatch(name):
        raise ConfigError(f"{owner} 字段 name 必须是 CLI 安全的名称")
    module = _text(getattr(spec, "module", None), "module", owner)
    if not _MODULE.fullmatch(module):
        raise ConfigError(f"{owner} 字段 module 必须是 Python 模块名")
    _text(getattr(spec, "default_host", None), "default_host", owner)
    runtime = getattr(spec, "runtime", None)
    if runtime not in ("hf", "python"):
        raise ConfigError(f"{owner} 字段 runtime 必须是 'hf' 或 'python'")
    endpoint_key = getattr(spec, "endpoint_key", None)
    if endpoint_key is not None:
        _text(endpoint_key, "endpoint_key", owner)
    allowed_endpoints = getattr(spec, "allowed_endpoints", ())
    if not isinstance(allowed_endpoints, tuple) or any(
        not isinstance(endpoint, str)
        or not endpoint
        or not endpoint.isprintable()
        or endpoint.strip() != endpoint
        for endpoint in allowed_endpoints
    ):
        raise ConfigError(
            f"{owner} 字段 allowed_endpoints 必须是由非空字符串组成的元组"
        )
    version = getattr(spec, "version", None)
    if version is not None:
        _text(version, "version", owner)
    info_actions = getattr(spec, "info_actions", ())
    if not isinstance(info_actions, tuple) or any(
        not isinstance(action, str) or not _NAME.fullmatch(action)
        for action in info_actions
    ):
        raise ConfigError(f"{owner} 字段 info_actions 必须是由 CLI 安全名称组成的元组")
    if len(set(info_actions)) != len(info_actions) or any(
        action in ("download", "plan") for action in info_actions
    ):
        raise ConfigError(f"{owner} 字段 info_actions 包含重复或保留的操作名称")
    for method in _METHODS:
        if not callable(getattr(spec, method, None)):
            raise ConfigError(f"{owner} 缺少可调用方法 {method}")


def _load_spec(entry_point: Any) -> AdapterSpec:
    label = _entry_point_label(entry_point)
    try:
        loaded = entry_point.load()
    except Exception as exc:
        raise ConfigError(
            f"无法加载 adapter entry point {label}: {_error_detail(exc)}"
        ) from exc
    if isinstance(loaded, type):
        try:
            loaded = loaded()
        except Exception as exc:
            raise ConfigError(
                f"无法实例化 adapter entry point {label}: {_error_detail(exc)}"
            ) from exc
    try:
        _validate_spec(loaded, label)
    except ConfigError as exc:
        raise ConfigError(f"无效的 adapter entry point {label}: {exc}") from exc
    except Exception as exc:
        raise ConfigError(
            f"无法校验 adapter entry point {label}: {_error_detail(exc)}"
        ) from exc
    return cast(AdapterSpec, loaded)


def _discover() -> list[Any]:
    try:
        return list(entry_points(group=ENTRY_POINT_GROUP))
    except Exception as exc:
        raise ConfigError(
            f"无法发现 adapter entry points（group={ENTRY_POINT_GROUP!r}）: "
            f"{_error_detail(exc)}"
        ) from exc


def load_adapters() -> dict[str, AdapterSpec]:
    """Return all adapter specs, discovering external entry points once."""

    global _CACHE
    if _CACHE is not None:
        return dict(_CACHE)

    specs = dict(BUILTIN_SPECS)
    for name, spec in specs.items():
        _validate_spec(spec, name)

    for entry_point in _discover():
        spec = _load_spec(entry_point)
        if spec.name in RESERVED_NAMES and spec.name not in BUILTIN_SPECS:
            raise ConfigError(f"adapter 名称 {spec.name!r} 与内置命令冲突")
        # Built-in names are reserved. For duplicate external names, the first
        # discovered entry point wins as well.
        if spec.name in specs:
            continue
        specs[spec.name] = spec
    _CACHE = specs
    return dict(specs)


def get_adapter(name: str) -> AdapterSpec:
    """Return a registered adapter by command name."""

    specs = load_adapters()
    if not isinstance(name, str) or name not in specs:
        raise ConfigError(f"未知下载 adapter: {name}")
    return specs[name]


def list_adapters() -> dict[str, AdapterSpec]:
    """Return a snapshot of all registered adapter specs."""

    return load_adapters()


def clear_cache() -> None:
    """Forget discovered entry points (primarily useful for tests)."""

    global _CACHE
    _CACHE = None
