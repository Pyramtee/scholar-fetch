"""Optional automatic login provider for Fudan University."""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import stat
import subprocess as sp
import sysconfig
import tempfile
import time
from pathlib import Path
from typing import Any

from ..config import load_profile
from .. import credentials
from ..errors import AuthStateError, AuthenticationRequired, ConfigError
from ..packages import ENV, browser_libs, prepare
from ..sandbox import browser_sandbox
from .base import CampusProvider, ProviderContext, ProviderStatus

fudan_sandbox = browser_sandbox

AUTH_HOSTNAME = "xsrz.fudan.edu.cn"
DEFAULT_TIMEOUT = 65


def check_mode(info: os.stat_result) -> None:
    """Require the original private, single-link credential-file mode."""

    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise ValueError("凭据必须是本人所有的 0700 普通文件，不能使用链接")


def check_file(path: Path) -> None:
    """Check the credential file and its parent without reading its contents."""

    parent = path.parent.lstat()
    if not (
        stat.S_ISDIR(parent.st_mode)
        and parent.st_uid == os.getuid()
        and stat.S_IMODE(parent.st_mode) == 0o700
    ):
        raise ValueError("凭据父目录必须是本人所有的 0700 目录")
    check_mode(path.lstat())


def read_credentials(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read credentials once, only after the caller has verified the endpoint."""

    path = Path(path).expanduser()
    check_file(path)
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        check_mode(os.fstat(stream.fileno()))
        try:
            data = json.loads(stream.read(16384))
            if all(
                isinstance(data[key], str) and data[key]
                for key in ("account", "password")
            ):
                return {key: data[key] for key in ("account", "password")}
        except (ValueError, KeyError, TypeError):
            pass
    raise ValueError("凭据格式异常，需包含 account 和 password")


def _campus(ctx: ProviderContext) -> dict[str, Any]:
    campus = ctx.config.get("campus")
    if not isinstance(campus, dict):
        raise ConfigError("复旦 provider 需要 campus 配置对象")
    return campus


def _required(campus: dict[str, Any], key: str) -> str:
    value = campus.get(key)
    if not isinstance(value, (str, os.PathLike)) or not str(value):
        raise ConfigError(f"复旦 provider 缺少 campus.{key}")
    return str(value)


class FudanProvider(CampusProvider):
    name = "fudan"
    requires_credentials = True
    required_tools: tuple[str, ...] = ("node", "chromium")

    def status(self, ctx: ProviderContext) -> ProviderStatus:
        try:
            state = ctx.channel.status()
        except AuthenticationRequired:
            state = "login_required"

        if state == "ready":
            return "ready"
        if state == "login_required":
            if ctx.channel.check_auth_endpoint(AUTH_HOSTNAME):
                return "login_required"
            return "unsupported"
        if state in ("unsupported", "failed"):
            return state
        return "failed"

    def _run_browser(
        self, ctx: ProviderContext, credentials: dict[str, str] | None
    ) -> dict[str, Any]:
        campus = _campus(ctx)
        node_value = campus.get("node") or ctx.config.get("node")
        chromium_value = campus.get("chromium") or ctx.config.get("chromium")
        if not node_value or not chromium_value:
            raise ConfigError("复旦 provider 需要可用的 node 和 chromium 路径")
        node = Path(node_value).expanduser()
        chromium = Path(chromium_value).expanduser()
        portal_ip = str(ipaddress.IPv4Address(_required(campus, "portal_ip")))
        idp_ip = str(ipaddress.IPv4Address(_required(campus, "idp_ip")))
        timeout_value = ctx.timeout
        if timeout_value is None:
            timeout_value = campus.get("timeout", DEFAULT_TIMEOUT)
        try:
            timeout = float(timeout_value)
        except (TypeError, ValueError):
            raise ConfigError("复旦认证超时必须是数字") from None

        options: dict[str, Any] = {
            "chromium": str(chromium),
            "portal": portal_ip,
            "idp": idp_ip,
        }
        if credentials is not None:
            options["credentials"] = credentials

        profile = load_profile(ctx.config.get("profile_reference"), config=ctx.config)
        profile_packages = profile.get("packages")
        if not isinstance(profile_packages, dict):
            raise ConfigError("当前 profile 缺少 packages 对象")
        sandbox_packages: dict[str, Any] = {}
        for name in ("slirp4netns", "libslirp0"):
            item = profile_packages.get(name)
            if not isinstance(item, dict):
                raise ConfigError(f"当前 profile 缺少 packages.{name}")
            sandbox_packages[name] = item

        with tempfile.TemporaryDirectory(prefix="scholar-auth-") as directory:
            work = Path(directory)
            prepare(
                {**browser_libs(ctx.config), **sandbox_packages},
                work,
                config=ctx.config,
                cache_dir=ctx.config.get("cache_dir"),
            )
            machine = platform.machine().lower()
            multiarch = sysconfig.get_config_var("MULTIARCH")
            if not isinstance(multiarch, str) or not multiarch:
                multiarch = {
                    "x86_64": "x86_64-linux-gnu",
                    "amd64": "x86_64-linux-gnu",
                    "aarch64": "aarch64-linux-gnu",
                    "arm64": "aarch64-linux-gnu",
                }.get(machine)
            if not multiarch:
                raise ConfigError("无法确定复旦认证依赖的 multiarch 目录")
            lib_dir = f"helper/usr/lib/{multiarch}"
            command = [str(node), str(Path(__file__).with_name("fudan_login.mjs"))]
            try:
                stdout, _stderr = fudan_sandbox.run(
                    command,
                    options,
                    work,
                    [portal_ip, idp_ip],
                    timeout,
                    {
                        **ENV,
                        "HOME": str(work),
                        "TMPDIR": str(work),
                        "SCHOLAR_FETCH_LIB_DIR": lib_dir,
                        "LD_LIBRARY_PATH": str(work / lib_dir),
                    },
                    work / "helper/usr/bin/slirp4netns",
                )
            except sp.TimeoutExpired:
                raise AuthStateError("复旦认证超时，已停止浏览器进程") from None
            except sp.CalledProcessError as exc:
                raise AuthStateError(
                    f"复旦无头浏览器启动失败 ({exc.returncode})，请运行 doctor"
                ) from None

            try:
                info = json.loads(stdout)
            except (ValueError, TypeError):
                raise AuthStateError("复旦认证返回无效结果") from None
            if not isinstance(info, dict) or not isinstance(info.get("state"), str):
                raise AuthStateError("复旦认证返回无效结果")
            return info

    def login(self, ctx: ProviderContext) -> dict[str, Any]:
        # Verify the intercepted TLS identity before touching credentials or
        # starting a browser. This also makes direct provider calls safe.
        state = self.status(ctx)
        if state == "ready":
            return {"state": "ready"}
        if state != "login_required":
            raise AuthStateError("当前通道未确认是复旦认证入口，未启动登录")

        credential_values = credentials.load_credentials(self.name, ctx.config)
        info = self._run_browser(ctx, credential_values)
        if info["state"] != "success":
            raise AuthStateError(
                f"复旦认证未完成 ({info['state']})，已停止。请参阅 docs/DEBUG.md"
            )

        for delay in (1, 2, 4):
            time.sleep(delay)
            try:
                state = ctx.channel.status()
            except AuthenticationRequired:
                continue
            if state == "ready":
                return info
        raise AuthStateError("校方返回成功，下载通道暂未恢复，请稍后运行 status")

    def inspect(self, ctx: ProviderContext) -> dict[str, Any]:
        # Inspect never reads credentials and never submits the login form.
        info = self._run_browser(ctx, None)
        return {**info, "provider": self.name}
