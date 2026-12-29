"""Safe, read-only quickstart diagnostics and dependency suggestions.

The helpers in this module never install packages, invoke ``sudo``, submit
campus credentials, or call a download adapter.  Interactive use is limited to
offering to create a missing site configuration.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shlex
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import config as config_module
from . import runtime
from .errors import ConfigError
from .packages import ENV

_READY_STATUSES = {"ready", "created"}

_PACKAGE_MANAGERS = {
    "apt": ("apt-get", "sudo apt install"),
    "dnf": ("dnf", "sudo dnf install"),
    "pacman": ("pacman", "sudo pacman -S"),
    "zypper": ("zypper", "sudo zypper install"),
}

_DISTRO_MANAGERS = {
    "apt": {
        "debian",
        "ubuntu",
        "linuxmint",
        "pop",
        "kali",
        "neon",
        "raspbian",
    },
    "dnf": {"fedora", "rhel", "centos", "rocky", "alma", "amzn", "amazon"},
    "pacman": {"arch", "manjaro", "endeavouros"},
    "zypper": {"opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles", "sled"},
}

_TOOL_PACKAGES = {
    "apt": {
        "bwrap": "bubblewrap",
        "unshare": "util-linux",
        "nft": "nftables",
        "dpkg-deb": "dpkg",
        "openssl": "openssl",
        "curl": "curl",
        "libseccomp": "libseccomp2",
        "ssh": "openssh-client",
        "node": "nodejs",
        "chromium": "chromium",
    },
    "dnf": {
        "bwrap": "bubblewrap",
        "unshare": "util-linux",
        "nft": "nftables",
        "dpkg-deb": "dpkg",
        "openssl": "openssl",
        "curl": "curl",
        "libseccomp": "libseccomp",
        "ssh": "openssh-clients",
        "node": "nodejs",
        "chromium": "chromium",
    },
    "pacman": {
        "bwrap": "bubblewrap",
        "unshare": "util-linux",
        "nft": "nftables",
        "dpkg-deb": "dpkg",
        "openssl": "openssl",
        "curl": "curl",
        "libseccomp": "libseccomp",
        "ssh": "openssh",
        "node": "nodejs",
        "chromium": "chromium",
    },
    "zypper": {
        "bwrap": "bubblewrap",
        "unshare": "util-linux",
        "nft": "nftables",
        "dpkg-deb": "dpkg",
        "openssl": "openssl",
        "curl": "curl",
        "libseccomp": "libseccomp",
        "ssh": "openssh",
        "node": "nodejs",
        "chromium": "chromium",
    },
}

_TOOL_NAMES = {
    "node": ("node", "nodejs"),
    "chromium": (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
    ),
}


class _StepError(Exception):
    """An expected diagnostic failure with a safe remediation command."""

    def __init__(self, message: str, next_command: str, status: str = "failed"):
        super().__init__(message)
        self.next_command = next_command
        self.status = status


def _site_path(config: Mapping[str, Any]) -> Path:
    for key in ("_site_path", "site_path", "config_file"):
        value = config.get(key)
        if isinstance(value, (str, os.PathLike)) and str(value).strip():
            return Path(value).expanduser()

    environment = os.environ.get("SCHOLAR_FETCH_SITE")
    if environment and environment.strip():
        return Path(environment).expanduser()

    config_dir = config.get("config_dir")
    if isinstance(config_dir, (str, os.PathLike)) and str(config_dir).strip():
        return Path(config_dir).expanduser() / "site.json"

    config_home = os.environ.get("XDG_CONFIG_HOME")
    root = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return root / "scholar-fetch" / "site.json"


def _config_command(path: Path) -> str:
    if path.exists():
        return "scholar-fetch config validate --json"
    site = shlex.quote(str(path))
    return f"scholar-fetch --site {site} config init --json"


def _create_missing_config(path: Path, interactive: bool) -> tuple[str, dict[str, Any]]:
    if not interactive:
        return "missing", {"path": str(path), "interactive": False}

    try:
        answer = input(f"配置文件 {path} 不存在，是否现在创建？[y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in {"y", "yes"}:
        return "declined", {"path": str(path), "interactive": True}

    created = config_module.config_init(path)
    return "created", {"path": str(created), "interactive": True}


def _runtime_status(
    config: Mapping[str, Any], cache: dict[str, Any] | None = None
) -> dict[str, Any]:
    if cache is not None and "value" in cache:
        return cache["value"]
    result = runtime.hf_runtime_status(config)
    if cache is not None:
        cache["value"] = result
    return result


def _service_config(
    service: str,
    config: Mapping[str, Any],
    runtime_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    working = dict(config)
    if service != "hf" or working.get("hf_prefix"):
        return working

    state = _runtime_status(working, runtime_cache)
    if state.get("status") != "ready":
        command = (
            "scholar-fetch runtime repair --json"
            if state.get("status") == "broken"
            else "scholar-fetch runtime ensure --json"
        )
        raise _StepError(
            "HF runtime 尚未就绪；quickstart 不会自动创建或修复 runtime",
            command,
            status="action_required",
        )
    prefix = state.get("prefix")
    if not isinstance(prefix, (str, os.PathLike)) or not str(prefix):
        raise _StepError(
            "HF runtime 状态缺少 prefix；quickstart 不会自动创建 runtime",
            "scholar-fetch runtime doctor --json",
            status="action_required",
        )
    working["hf_prefix"] = str(prefix)
    return working


def _channel_check(
    service: str, config: Mapping[str, Any], *, test: bool
) -> dict[str, Any]:
    from . import auth, channel

    profile = config_module.load_profile(
        config.get("profile_reference"), config=dict(config)
    )
    with tempfile.TemporaryDirectory(prefix="scholar-fetch-quickstart-") as directory:
        selected = channel.Channel(
            Path(directory), profile, dict(config), debug=False, service=service
        )
        if test:
            selected.run("test")
        selected.activate()
        campus = config.get("campus")
        timeout = campus.get("timeout") if isinstance(campus, Mapping) else None
        state = auth.status(
            selected,
            config,
            portal_url=config.get("portal_url"),
            timeout=timeout,
        )
    return {
        "provider": state.get("provider"),
        "sandbox": "ready",
        "status": state.get("status", "failed"),
    }


def _doctor(
    service: str,
    config: Mapping[str, Any],
    runtime_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from . import cli

    working = _service_config(service, config, runtime_cache)
    diagnostics = cli.diagnostics(service, working)
    if service == "core":
        return {"diagnostics": diagnostics, "status": "ready"}
    return {"diagnostics": diagnostics, **_channel_check(service, working, test=True)}


def _status(
    config: Mapping[str, Any], runtime_cache: dict[str, Any] | None = None
) -> dict[str, Any]:
    return _channel_check(
        "hf", _service_config("hf", config, runtime_cache), test=False
    )


def _remediation(step: str, status: str, path: Path) -> str | None:
    if step == "config":
        return _config_command(path)
    if step == "doctor_core":
        return "scholar-fetch setup --dry-run --json"
    if step in ("doctor_hf", "doctor_gcs") and status == "login_required":
        return "scholar-fetch auth login --json"
    if step == "doctor_hf":
        return "scholar-fetch runtime doctor --json"
    if step == "doctor_gcs":
        return "scholar-fetch setup --dry-run --json"
    if step == "runtime_doctor":
        if status == "broken":
            return "scholar-fetch runtime repair --json"
        return "scholar-fetch runtime ensure --json"
    if step == "status":
        if status == "login_required":
            return "scholar-fetch auth login --json"
        if status == "unsupported":
            return "scholar-fetch doctor --service auth --json"
        return "scholar-fetch status --json"
    return None


def _clean_error(error: Exception) -> str:
    from .channel import sanitized

    return sanitized(str(error) or type(error).__name__)[-2000:]


def run(config: Mapping[str, Any], interactive: bool = True) -> dict[str, Any]:
    """Inspect configuration, dependencies, runtime, and channel status in order.

    A missing configuration can be created only after an explicit interactive
    confirmation.  Every diagnostic is isolated so one failure does not hide the
    results of later stages.
    """

    if not isinstance(config, Mapping):
        raise ConfigError("配置必须是 JSON 对象")
    if not isinstance(interactive, bool):
        raise ConfigError("interactive 必须是布尔值")

    working = dict(config)
    path = _site_path(working)
    try:
        config_module.validate_config(working)
    except ConfigError as exc:
        return {
            "schema_version": 1,
            "config": str(path),
            "interactive": interactive,
            "status": "failed",
            "next_command": _config_command(path),
            "steps": [
                {
                    "step": "config",
                    "command": "scholar-fetch config validate --json",
                    "status": "invalid",
                    "next_command": _config_command(path),
                    "error": _clean_error(exc),
                }
            ],
        }

    config_result: dict[str, Any]
    try:
        if path.is_file():
            config_module.load_config(path)
            config_status = "ready"
            config_result = {"path": str(path)}
        elif path.exists():
            config_status = "invalid"
            config_result = {"path": str(path), "error": "配置路径不是普通文件"}
        else:
            config_status, config_result = _create_missing_config(path, interactive)
            if config_status == "created":
                working = config_module.load_config(path)
    except Exception as exc:
        config_status = "failed"
        config_result = {"path": str(path), "error": _clean_error(exc)}

    steps: list[dict[str, Any]] = [
        {
            "step": "config",
            "command": "scholar-fetch config validate --json",
            "status": config_status,
            "next_command": None,
            "details": config_result,
        }
    ]

    runtime_cache: dict[str, Any] = {}
    checks: tuple[tuple[str, str, str], ...] = (
        ("doctor_core", "core", "scholar-fetch doctor --service core --json"),
        ("doctor_hf", "hf", "scholar-fetch doctor --service hf --json"),
        ("doctor_gcs", "gcs", "scholar-fetch doctor --service gcs --json"),
    )
    for step, service, command in checks:
        remediation = None
        try:
            details = _doctor(service, working, runtime_cache)
            status = str(details.get("status", "ready"))
            if step == "doctor_core" and status == "ready":
                try:
                    details["dependencies"] = dependency_plan(working)
                except ConfigError:
                    details["dependencies"] = []
            error = None
        except Exception as exc:
            details = {}
            status = str(getattr(exc, "status", "failed"))
            remediation = getattr(exc, "next_command", None)
            error = _clean_error(exc)
        item: dict[str, Any] = {
            "step": step,
            "command": command,
            "status": status,
            "next_command": remediation,
            "details": details,
        }
        if error is not None:
            item["error"] = error
        steps.append(item)

    try:
        runtime_details = _runtime_status(working, runtime_cache)
        runtime_status = str(runtime_details.get("status", "failed"))
        runtime_error = None
    except Exception as exc:
        runtime_details = {}
        runtime_status = "failed"
        runtime_error = _clean_error(exc)
    runtime_item: dict[str, Any] = {
        "step": "runtime_doctor",
        "command": "scholar-fetch runtime doctor --json",
        "status": runtime_status,
        "next_command": None,
        "details": runtime_details,
    }
    if runtime_error is not None:
        runtime_item["error"] = runtime_error
    steps.append(runtime_item)

    try:
        status_details = _status(working, runtime_cache)
        channel_status = str(status_details.get("status", "failed"))
        status_error = None
        status_remediation = None
    except Exception as exc:
        status_details = {}
        channel_status = str(getattr(exc, "status", "failed"))
        status_remediation = getattr(exc, "next_command", None)
        status_error = _clean_error(exc)
    status_item: dict[str, Any] = {
        "step": "status",
        "command": "scholar-fetch status --json",
        "status": channel_status,
        "next_command": status_remediation,
        "details": status_details,
    }
    if status_error is not None:
        status_item["error"] = status_error
    steps.append(status_item)

    for index, item in enumerate(steps):
        if item["status"] in _READY_STATUSES:
            if index + 1 < len(steps):
                item["next_command"] = steps[index + 1]["command"]
            continue
        if not item.get("next_command"):
            item["next_command"] = _remediation(
                str(item["step"]), str(item["status"]), path
            )

    next_command = next(
        (
            str(item["next_command"])
            for item in steps
            if item["status"] not in _READY_STATUSES and item.get("next_command")
        ),
        "scholar-fetch hf download OWNER/REPO --dry-run --no-login --json",
    )
    if any(item["status"] in {"failed", "invalid"} for item in steps):
        overall = "failed"
    elif any(item["status"] not in _READY_STATUSES for item in steps):
        overall = "action_required"
    else:
        overall = "ready"

    return {
        "schema_version": 1,
        "config": str(path),
        "interactive": interactive,
        "status": overall,
        "next_command": next_command,
        "steps": steps,
    }


def _manager_for_platform() -> str | None:
    if platform.system().lower() != "linux":
        return None

    try:
        release = platform.freedesktop_os_release()
    except (AttributeError, OSError):
        release = {}
    identifiers = [
        identifier
        for value in (release.get("ID", ""), release.get("ID_LIKE", ""))
        for identifier in str(value).lower().split()
    ]
    for manager, names in _DISTRO_MANAGERS.items():
        if any(identifier in names for identifier in identifiers):
            return manager

    for manager, (executable, _command) in _PACKAGE_MANAGERS.items():
        if shutil.which(executable, path=ENV["PATH"]):
            return manager
    return None


def _tool_available(tool: str, config: Mapping[str, Any]) -> bool:
    if tool == "libseccomp":
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            return False
        return True
    configured = config.get(tool)
    if configured is not None:
        if not isinstance(configured, (str, os.PathLike)) or not str(configured):
            return False
        try:
            candidate = Path(configured).expanduser()
            return candidate.is_file() and os.access(candidate, os.X_OK)
        except OSError:
            return False
    return any(
        shutil.which(name, path=ENV["PATH"]) for name in _TOOL_NAMES.get(tool, (tool,))
    )


def _required_tools(config: Mapping[str, Any]) -> list[str]:
    tools = ["bwrap", "unshare", "nft", "dpkg-deb", "openssl", "curl", "libseccomp"]
    if config.get("package_host"):
        tools.append("ssh")

    provider_name = config.get("campus_provider", "manual")
    if provider_name != "manual":
        from .campus import get_provider

        try:
            provider = get_provider(str(provider_name))
        except ConfigError:
            provider = None
        if provider is not None:
            tools.extend(
                tool
                for tool in getattr(provider, "required_tools", ())
                if tool not in tools
            )
    return tools


def dependency_plan(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return package-manager suggestions for missing host tools.

    The returned commands are inert strings.  This function never executes a
    package manager and never invokes ``sudo`` itself.
    """

    if not isinstance(config, Mapping):
        raise ConfigError("配置必须是 JSON 对象")

    missing = [
        tool for tool in _required_tools(config) if not _tool_available(tool, config)
    ]
    if not missing:
        return []

    manager = _manager_for_platform()
    if manager is None:
        raise ConfigError("无法为当前平台确定 apt/dnf/pacman/zypper 安装建议")

    packages = _TOOL_PACKAGES[manager]
    grouped: dict[str, list[str]] = {}
    for tool in missing:
        package = packages.get(tool, tool)
        grouped.setdefault(package, []).append(tool)

    prefix = _PACKAGE_MANAGERS[manager][1]
    return [
        {
            "manager": manager,
            "package": package,
            "tools": tools,
            "command": f"{prefix} {package}",
        }
        for package, tools in grouped.items()
    ]


__all__ = ["dependency_plan", "run"]
