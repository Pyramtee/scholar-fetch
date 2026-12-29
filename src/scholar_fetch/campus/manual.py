"""Default campus provider: the user authenticates in their own browser."""

from __future__ import annotations

import sys
import time
import webbrowser
from typing import Any

from ..errors import AuthenticationRequired, ConfigError
from .base import CampusProvider, ProviderContext, ProviderStatus

DEFAULT_TIMEOUT = 180
POLL_INTERVAL = 2


class ManualProvider(CampusProvider):
    name = "manual"

    @staticmethod
    def _portal_url(ctx: ProviderContext) -> str | None:
        campus = ctx.config.get("campus") or {}
        if not isinstance(campus, dict):
            raise ConfigError("campus 配置必须是对象")
        portal = ctx.portal_url or campus.get("portal_url")
        if portal is None or portal == "":
            return None
        if not isinstance(portal, str):
            raise ConfigError("校园门户 URL 必须是字符串")
        return portal

    @staticmethod
    def _timeout(ctx: ProviderContext) -> float:
        campus = ctx.config.get("campus") or {}
        value = ctx.timeout
        if value is None and isinstance(campus, dict):
            value = campus.get("timeout", DEFAULT_TIMEOUT)
        if value is None:
            value = DEFAULT_TIMEOUT
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            raise ConfigError("校园认证超时必须是数字") from None

    def status(self, ctx: ProviderContext) -> ProviderStatus:
        try:
            state = ctx.channel.status()
        except AuthenticationRequired:
            return "login_required"
        if state in ("ready", "login_required", "unsupported", "failed"):
            return state
        return "failed"

    def login(self, ctx: ProviderContext) -> dict[str, Any]:
        portal = self._portal_url(ctx)
        if portal is None:
            return {
                "state": "portal_required",
                "message": "未配置校园门户，请设置 campus.portal_url 或使用 --portal-url。",
            }

        timeout = self._timeout(ctx)
        try:
            opened = bool(webbrowser.open(portal))
        except Exception:
            # A missing desktop browser must not prevent the user from copying
            # the portal URL into a browser themselves.
            opened = False

        if opened:
            print("已尝试在浏览器中打开校园门户：", file=sys.stderr)
        else:
            print("无法自动打开浏览器，请手动访问校园门户：", file=sys.stderr)
        print(portal, file=sys.stderr)
        print(
            f"等待校园认证完成（最多 {timeout:g} 秒）...", file=sys.stderr, flush=True
        )

        deadline = time.monotonic() + timeout
        while True:
            try:
                state = ctx.channel.status()
            except AuthenticationRequired:
                state = "login_required"
            if state == "ready":
                return {
                    "state": "ready",
                    "message": "校园认证已完成。",
                    "portal_url": portal,
                }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "state": "timeout",
                    "message": f"等待校园认证超时（{timeout:g} 秒）。",
                    "portal_url": portal,
                }
            time.sleep(min(POLL_INTERVAL, remaining))

    def inspect(self, ctx: ProviderContext) -> dict[str, Any]:
        portal = self._portal_url(ctx)
        return {
            "provider": self.name,
            "portal_url": portal,
            "portal_configured": portal is not None,
        }
