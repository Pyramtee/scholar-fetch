"""Campus-neutral authentication orchestration."""

from __future__ import annotations

import fcntl
import getpass
import time
from pathlib import Path
from typing import Any, Mapping

from . import credentials
from .campus import get_provider
from .campus.base import ProviderContext
from .errors import AuthStateError
from .packages import private


def context(
    channel: Any,
    config: Mapping[str, Any],
    debug: bool = False,
    portal_url: str | None = None,
    timeout: int | None = None,
) -> ProviderContext:
    return ProviderContext(
        channel=channel,
        config=dict(config),
        debug=debug,
        portal_url=portal_url,
        timeout=timeout,
    )


def status(channel: Any, config: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
    provider = get_provider(config.get("campus_provider", "manual"))
    ctx = context(channel, config, **kwargs)
    state = provider.status(ctx)
    return {"provider": provider.name, "status": state}


def inspect(channel: Any, config: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
    provider = get_provider(config.get("campus_provider", "manual"))
    return provider.inspect(context(channel, config, **kwargs))


def setup(config: Mapping[str, Any], backend: str | None = None) -> dict[str, Any]:
    """Interactively store credentials for the configured automatic provider."""

    provider = get_provider(config.get("campus_provider", "manual"))
    if not getattr(provider, "requires_credentials", False):
        return {
            "schema_version": 1,
            "provider": provider.name,
            "status": "not_required",
            "message": f"{provider.name} provider 不需要校园凭据",
        }
    backend_info = credentials.setup_backend(config, backend)
    account = input("校园账号: ").strip()
    if not account:
        raise AuthStateError("校园账号不能为空")
    password = getpass.getpass("校园密码: ")
    if not password:
        raise AuthStateError("校园密码不能为空")
    if backend is None:
        credentials.store_credentials(provider.name, account, password, config)
    else:
        credentials.store_credentials(
            provider.name, account, password, config, backend=backend
        )
    return {
        "schema_version": 1,
        "provider": provider.name,
        "status": "stored",
        "backend": backend_info,
    }


def logout(config: Mapping[str, Any], backend: str | None = None) -> dict[str, Any]:
    """Delete locally stored credentials and invoke an optional provider hook."""

    provider = get_provider(config.get("campus_provider", "manual"))
    if not getattr(provider, "requires_credentials", False):
        return {
            "schema_version": 1,
            "provider": provider.name,
            "status": "not_required",
        }
    if backend is None:
        credentials.delete_credentials(provider.name, config)
    else:
        credentials.delete_credentials(provider.name, config, backend=backend)
    hook = getattr(provider, "logout", None)
    if callable(hook):
        hook(config)
    return {
        "schema_version": 1,
        "provider": provider.name,
        "status": "logged_out",
    }


def authorize(
    channel: Any,
    config: Mapping[str, Any],
    allow: bool = False,
    **kwargs: Any,
) -> str:
    """Ensure the channel is ready, logging in only when explicitly allowed."""

    provider = get_provider(config.get("campus_provider", "manual"))
    ctx = context(channel, config, **kwargs)
    state = provider.status(ctx)
    if state == "ready":
        return state
    if not allow or state != "login_required":
        raise AuthStateError(
            f"当前校园通道需要认证（{state}），请运行 scholar-fetch auth login"
        )

    cache = private(
        Path(config.get("cache_dir") or Path.home() / ".cache/scholar-fetch"), True
    )
    with (cache / "login.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if provider.status(ctx) == "ready":
            return "ready"
        channel.trace(f"使用 {provider.name} provider 进行校园认证")
        result = provider.login(ctx)
        if result.get("state") not in ("success", "ready"):
            raise AuthStateError(
                f"校园认证未完成 ({result.get('state')})：{result.get('message', '')}".strip()
            )
        for delay in (1, 2, 4):
            time.sleep(delay)
            if provider.status(ctx) == "ready":
                return "ready"
    raise AuthStateError("校园页已确认成功，但下载通道暂未恢复，请稍后运行 status")
