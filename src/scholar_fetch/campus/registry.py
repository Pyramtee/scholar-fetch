"""Registry of built-in and entry-point campus authentication providers."""

from __future__ import annotations

from importlib.metadata import EntryPoint, entry_points

from ..errors import ConfigError
from .base import CampusProvider
from .fudan import FudanProvider
from .manual import ManualProvider

_ENTRY_POINT_GROUP = "scholar_fetch.providers"
_PROVIDER_METHODS = ("status", "login", "inspect")

_PROVIDERS: dict[str, type[CampusProvider]] = {
    "manual": ManualProvider,
    "fudan": FudanProvider,
}

# Discovery is process-wide and lazy so importing scholar_fetch does not load
# third-party provider code. Values are cached instances because an entry point
# may itself export an instance rather than a class.
_EXTERNAL_PROVIDERS: dict[str, CampusProvider] | None = None


def _entry_point_label(entry_point: EntryPoint) -> str:
    name = getattr(entry_point, "name", "<unknown>")
    value = getattr(entry_point, "value", "<unknown>")
    return f"{name!r} ({value})"


def _error_detail(error: Exception) -> str:
    detail = str(error)
    return f"{type(error).__name__}: {detail}" if detail else type(error).__name__


def _load_provider(entry_point: EntryPoint) -> CampusProvider:
    label = _entry_point_label(entry_point)
    try:
        loaded = entry_point.load()
    except Exception as exc:
        raise ConfigError(
            f"校园 provider entry point {label} 加载失败: {_error_detail(exc)}"
        ) from exc

    if isinstance(loaded, type):
        if not issubclass(loaded, CampusProvider):
            raise ConfigError(
                f"校园 provider entry point {label} 必须加载 CampusProvider 子类或实例"
            )
        try:
            provider = loaded()
        except Exception as exc:
            raise ConfigError(
                f"校园 provider entry point {label} 的 "
                f"CampusProvider 子类实例化失败: {_error_detail(exc)}"
            ) from exc
    elif isinstance(loaded, CampusProvider):
        provider = loaded
    else:
        raise ConfigError(
            f"校园 provider entry point {label} 必须加载 CampusProvider 子类或实例"
        )

    try:
        name = getattr(provider, "name", None)
        requires_credentials = getattr(provider, "requires_credentials", False)
        required_tools = getattr(provider, "required_tools", ())
        missing = [
            method
            for method in _PROVIDER_METHODS
            if not callable(getattr(provider, method, None))
        ]
    except Exception as exc:
        raise ConfigError(
            f"校园 provider entry point {label} 校验失败: {_error_detail(exc)}"
        ) from exc

    if not isinstance(name, str) or not name.strip():
        raise ConfigError(
            f"校园 provider entry point {label} 的 provider.name 必须是非空字符串"
        )
    if not isinstance(requires_credentials, bool):
        raise ConfigError(
            f"校园 provider entry point {label} 的 requires_credentials 必须是布尔值"
        )
    if not isinstance(required_tools, (list, tuple)) or any(
        not isinstance(tool, str) or not tool.strip() for tool in required_tools
    ):
        raise ConfigError(
            f"校园 provider entry point {label} 的 required_tools 必须是非空工具名称列表"
        )
    if missing:
        raise ConfigError(
            f"校园 provider {name!r}（entry point {label}）必须实现可调用的 "
            f"status/login/inspect；缺少: {', '.join(missing)}"
        )
    return provider


def _discover_external_providers() -> dict[str, CampusProvider]:
    global _EXTERNAL_PROVIDERS

    if _EXTERNAL_PROVIDERS is not None:
        return _EXTERNAL_PROVIDERS

    providers: dict[str, CampusProvider] = {}
    try:
        discovered = entry_points(group=_ENTRY_POINT_GROUP)
        for entry_point in discovered:
            provider = _load_provider(entry_point)
            name = provider.name
            # Built-in names are reserved. For duplicate external names, the
            # first discovered entry point wins as well.
            if name in _PROVIDERS or name in providers:
                continue
            providers[name] = provider
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(
            f"发现校园 provider entry point 失败 "
            f"（group={_ENTRY_POINT_GROUP!r}）: {_error_detail(exc)}"
        ) from exc

    _EXTERNAL_PROVIDERS = providers
    return providers


def get_provider(name: str) -> CampusProvider:
    """Return a provider instance or raise a user-facing configuration error."""

    if not isinstance(name, str) or not name:
        raise ConfigError(f"未知校园 provider: {name}")

    external = _discover_external_providers()
    if name in _PROVIDERS:
        return _PROVIDERS[name]()
    if name in external:
        return external[name]
    raise ConfigError(f"未知校园 provider: {name}")


def list_providers() -> dict[str, CampusProvider]:
    """Return all built-in and discovered providers keyed by their names."""

    providers = {name: provider() for name, provider in _PROVIDERS.items()}
    providers.update(_discover_external_providers())
    return providers
