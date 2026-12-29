"""User configuration and profile loading for scholar-fetch.

Configuration is deliberately loaded only when requested.  Importing this
module never reads a repository, user, or environment-specific site file.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import platform
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .errors import ConfigError

_PROFILE_DIR = Path(__file__).resolve().parent / "profiles"
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_LEGACY_PROFILE = re.compile(r"^profiles/([A-Za-z0-9][A-Za-z0-9._-]*)(?:\.json)?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TOOL_KEYS = ("bwrap", "node", "chromium", "hf_prefix")
_LEGACY_IP_KEYS = ("portal_ip", "idp_ip", "guide_ip")


def _home_dir() -> Path:
    try:
        return Path.home()
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"无法确定用户家目录: {exc}") from exc


def _xdg_dir(variable: str, fallback: str) -> Path:
    value = os.environ.get(variable)
    if value:
        try:
            return Path(value).expanduser()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ConfigError(f"{variable} 路径无效: {exc}") from exc
    return _home_dir() / fallback


def _which(*names: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _is_executable(path: str | os.PathLike[str]) -> bool:
    candidate = Path(path).expanduser()
    return candidate.is_file() and os.access(candidate, os.X_OK)


def _first_executable(paths: list[str | os.PathLike[str]]) -> str | None:
    for path in paths:
        if _is_executable(path):
            return str(Path(path).expanduser())
    return None


def _detect_bwrap() -> str | None:
    found = _which("bwrap")
    if found:
        return found
    return _first_executable(
        [
            _home_dir() / ".local/bin/bwrap",
            "/usr/bin/bwrap",
            "/usr/local/bin/bwrap",
            "/snap/bin/bwrap",
        ]
    )


def _detect_node() -> str | None:
    found = _which("node")
    if found:
        return found
    return _first_executable(
        [
            _home_dir() / ".local/bin/node",
            "/usr/bin/node",
            "/usr/local/bin/node",
            "/snap/bin/node",
        ]
    )


def _detect_chromium() -> str | None:
    found = _which(
        "chromium", "chromium-browser", "google-chrome", "google-chrome-stable"
    )
    if found:
        return found

    candidates: list[str | os.PathLike[str]] = [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/snap/bin/chromium",
    ]
    playwright = _home_dir() / ".cache/ms-playwright"
    for pattern in (
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
    ):
        candidates.extend(sorted(playwright.glob(pattern), reverse=True))
    return _first_executable(candidates)


def _is_python_prefix(path: str | os.PathLike[str]) -> bool:
    return _is_executable(Path(path).expanduser() / "bin/python3")


def _detect_hf_prefix() -> str | None:
    for variable in ("CONDA_PREFIX", "VIRTUAL_ENV"):
        value = os.environ.get(variable)
        if value and _is_python_prefix(value):
            return str(Path(value).expanduser())

    python = _which("python3")
    if python:
        executable = Path(python).expanduser()
        prefix = executable.parent.parent
        if _is_python_prefix(prefix):
            return str(prefix)

    candidates: list[str | os.PathLike[str]] = [
        sys.prefix,
        Path(sys.executable).expanduser().parent.parent,
        _home_dir() / "miniforge3",
        _home_dir() / "anaconda3",
        "/opt/conda",
        "/usr/local",
        "/usr",
    ]
    for candidate in candidates:
        if _is_python_prefix(candidate):
            return str(Path(candidate).expanduser())
    return None


def _default_profile_name() -> str:
    machine = platform.machine().lower()
    return "v2-arm64" if machine in ("aarch64", "arm64") else "v2"


def _default_config() -> dict[str, Any]:
    config_home = _xdg_dir("XDG_CONFIG_HOME", ".config")
    cache_home = _xdg_dir("XDG_CACHE_HOME", ".cache")
    return {
        "active_profile": _default_profile_name(),
        "package_host": None,
        "bwrap": _detect_bwrap(),
        "hf_prefix": None,
        "hf_runtime": "managed",
        "node": _detect_node(),
        "chromium": _detect_chromium(),
        "http_timeout": 60,
        "campus_provider": "manual",
        "campus": {},
        "credential_store": "auto",
        "credential_file": None,
        "cache_dir": cache_home / "scholar-fetch",
        "config_dir": config_home / "scholar-fetch",
        "portal_url": None,
        # Legacy keys remain available to older callers, but contain no campus
        # address unless a user explicitly configures one.
        "portal_ip": None,
        "idp_ip": None,
        "guide_ip": None,
    }


def _read_json(path: Path, label: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"无法读取{label} {path}: {exc}") from exc
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ConfigError(f"{label} {path} 不是有效 JSON: {exc}") from exc


def _path_value(value: Any, field: str) -> Path:
    if isinstance(value, bool) or not isinstance(value, (str, os.PathLike)):
        raise ConfigError(f"{field} 必须是路径")
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise ConfigError(f"{field} 必须是路径") from exc
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{field} 必须是非空路径")
    try:
        return Path(raw).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"{field} 路径无效: {exc}") from exc


def resolve_config_path(site_path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the explicit, environment, or XDG configuration path."""

    if site_path is not None:
        return _path_value(site_path, "site_path")
    environment_path = os.environ.get("SCHOLAR_FETCH_SITE")
    if environment_path and environment_path.strip():
        return _path_value(environment_path, "SCHOLAR_FETCH_SITE")
    return _xdg_dir("XDG_CONFIG_HOME", ".config") / "scholar-fetch/site.json"


def _nonempty_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} 必须是非空字符串")
    return value


def _profile_name(value: Any, field: str = "active_profile") -> str:
    name = _nonempty_string(value, field)
    legacy = _LEGACY_PROFILE.fullmatch(name)
    if legacy:
        name = legacy.group(1)
    if name.endswith(".json"):
        name = name[:-5]
    if not _PROFILE_NAME.fullmatch(name):
        raise ConfigError(f"{field} 必须是有效的 profile 名称")
    return name


def _optional_tool_path(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return str(_path_value(value, field))


def _validate_ip(value: Any, field: str) -> None:
    if value is None:
        return
    address = _nonempty_string(value, field)
    try:
        ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError as exc:
        raise ConfigError(f"{field} 必须是 IPv4 地址") from exc


def validate_config(config: Mapping[str, Any]) -> None:
    """Validate a complete site configuration without modifying it."""

    if not isinstance(config, Mapping):
        raise ConfigError("配置必须是 JSON 对象")

    required = (
        "active_profile",
        "package_host",
        "http_timeout",
        "campus_provider",
        "campus",
        "cache_dir",
        "config_dir",
    )
    missing = [key for key in required if key not in config]
    if missing:
        raise ConfigError(f"配置缺少字段: {', '.join(missing)}")

    _profile_name(config["active_profile"])

    package_host = config["package_host"]
    if package_host is not None:
        _nonempty_string(package_host, "package_host")

    timeout = config["http_timeout"]
    try:
        valid_timeout = (
            not isinstance(timeout, bool)
            and isinstance(timeout, (int, float))
            and timeout > 0
            and math.isfinite(timeout)
        )
    except (OverflowError, TypeError, ValueError):
        valid_timeout = False
    if not valid_timeout:
        raise ConfigError("http_timeout 必须是正数")

    _nonempty_string(config["campus_provider"], "campus_provider")
    if not isinstance(config["campus"], dict):
        raise ConfigError("campus 必须是 JSON 对象")

    _path_value(config["cache_dir"], "cache_dir")
    _path_value(config["config_dir"], "config_dir")

    if config.get("hf_runtime", "managed") not in ("managed", "prefix"):
        raise ConfigError("hf_runtime 必须是 managed 或 prefix")
    if config.get("credential_store", "auto") not in (
        "auto",
        "keyring",
        "secret-tool",
        "file",
        "none",
    ):
        raise ConfigError("credential_store 必须是 auto/keyring/secret-tool/file/none")
    if config.get("credential_file") is not None:
        _path_value(config["credential_file"], "credential_file")

    for key in _TOOL_KEYS:
        if key in config:
            _optional_tool_path(config[key], key)

    if config.get("portal_url") is not None:
        _nonempty_string(config["portal_url"], "portal_url")
    for key in _LEGACY_IP_KEYS:
        _validate_ip(config.get(key), key)

    campus = config["campus"]
    if campus.get("credential_store") is not None and campus[
        "credential_store"
    ] not in (
        "auto",
        "keyring",
        "secret-tool",
        "file",
        "none",
    ):
        raise ConfigError(
            "campus.credential_store 必须是 auto/keyring/secret-tool/file/none"
        )
    if campus.get("credential_file") is not None:
        _path_value(campus["credential_file"], "campus.credential_file")
    if campus.get("portal_url") is not None:
        _nonempty_string(campus["portal_url"], "campus.portal_url")
    for key in _LEGACY_IP_KEYS:
        if key in campus:
            _validate_ip(campus[key], f"campus.{key}")


def _normalize_config(config: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(config)
    for key in ("cache_dir", "config_dir"):
        normalized[key] = _path_value(config[key], key)
    if normalized.get("credential_file") is not None:
        normalized["credential_file"] = _path_value(
            normalized["credential_file"], "credential_file"
        )
    for key in _TOOL_KEYS:
        if key in normalized:
            normalized[key] = _optional_tool_path(normalized[key], key)
    return normalized


def load_config(
    site_path: str | os.PathLike[str] | None = None, *, allow_missing: bool = False
) -> dict[str, Any]:
    """Load site configuration using explicit, environment, XDG, then defaults.

    ``allow_missing`` is intended for setup workflows that can create a missing
    explicit file after user confirmation.  Other commands still fail fast.
    """

    if not isinstance(allow_missing, bool):
        raise ConfigError("allow_missing 必须是布尔值")

    explicit = site_path is not None
    environment_path = os.environ.get("SCHOLAR_FETCH_SITE")
    use_environment = not explicit and bool(
        environment_path and environment_path.strip()
    )
    path = resolve_config_path(site_path)

    defaults = _default_config()
    use_defaults = False
    if allow_missing or (not explicit and not use_environment):
        try:
            path.stat()
        except FileNotFoundError:
            use_defaults = True
        except OSError as exc:
            raise ConfigError(f"无法检查配置文件 {path}: {exc}") from exc

    if use_defaults:
        config = defaults
    else:
        loaded = _read_json(path, "配置文件")
        if not isinstance(loaded, dict):
            raise ConfigError(f"配置文件 {path} 必须是 JSON 对象")
        config = {**defaults, **loaded}
        # Null tool values in a user file mean “use auto-detection”, matching
        # the defaults and keeping the example template directly usable.
        for key in _TOOL_KEYS:
            if config.get(key) is None:
                config[key] = defaults[key]

    config = _normalize_config(config)
    validate_config(config)
    return config


def _profile_filename(name: str) -> str:
    return name if name.endswith(".json") else f"{name}.json"


def _profile_path(
    name_or_path: str | os.PathLike[str], config: Mapping[str, Any]
) -> Path:
    if isinstance(name_or_path, os.PathLike):
        return _path_value(name_or_path, "profile")

    value = _nonempty_string(name_or_path, "profile")
    legacy = _LEGACY_PROFILE.fullmatch(value)
    if legacy:
        value = legacy.group(1)

    candidate = Path(value)
    if (
        candidate.is_absolute()
        or "/" in value
        or "\\" in value
        or value.startswith((".", "~"))
    ):
        return _path_value(value, "profile")

    name = _profile_name(value, "profile")
    config_dir_value = (
        config["config_dir"]
        if "config_dir" in config
        else _xdg_dir("XDG_CONFIG_HOME", ".config")
    )
    config_dir = _path_value(config_dir_value, "config_dir")
    user_path = config_dir / "profiles" / _profile_filename(name)
    if user_path.exists():
        return user_path

    builtin_path = _PROFILE_DIR / _profile_filename(name)
    if builtin_path.exists():
        return builtin_path

    # A plain relative filename is ambiguous with a profile name.  Prefer the
    # named user/built-in profiles above, but still accept an existing explicit
    # relative JSON path for callers that pass strings instead of Path objects.
    if candidate.is_file():
        return _path_value(value, "profile")
    raise ConfigError(f"找不到 profile {name!r}")


def _validate_profile(profile: Any, path: Path) -> dict[str, Any]:
    if not isinstance(profile, dict):
        raise ConfigError(f"profile {path} 必须是 JSON 对象")
    if "version" not in profile:
        raise ConfigError(f"profile {path} 缺少 version")
    _nonempty_string(profile["version"], f"profile {path} 的 version")
    if "packages" not in profile:
        raise ConfigError(f"profile {path} 缺少 packages")
    packages = profile["packages"]
    if not isinstance(packages, dict):
        raise ConfigError(f"profile {path} 的 packages 必须是 JSON 对象")

    for package_name, item in packages.items():
        field = f"profile {path} 的 packages.{package_name}"
        if not isinstance(package_name, str) or not package_name:
            raise ConfigError(f"profile {path} 包含无效包名")
        if not isinstance(item, dict):
            raise ConfigError(f"{field} 必须是 JSON 对象")
        _nonempty_string(item.get("url"), f"{field}.url")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ConfigError(f"{field}.sha256 必须是 64 位小写十六进制摘要")
    return profile


def load_profile(
    name_or_path: str | os.PathLike[str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load and validate a user or bundled ScholarTool profile."""

    if config is None:
        config = load_config()
    if not isinstance(config, Mapping):
        raise ConfigError("配置必须是 JSON 对象")

    selected = (
        config.get("active_profile", "v2") if name_or_path is None else name_or_path
    )
    path = _profile_path(selected, config)
    profile = _read_json(path, "profile")
    return _validate_profile(profile, path)


def _example_path() -> Path:
    candidates = (
        Path(__file__).resolve().parent / "data" / "site.example.json",
        Path(__file__).resolve().parents[2] / "site.example.json",
        Path.cwd() / "site.example.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ConfigError("找不到 site.example.json 模板")


def config_init(path: str | os.PathLike[str], force: bool = False) -> Path:
    """Create a user site configuration from the bundled example template."""

    if not isinstance(force, bool):
        raise ConfigError("force 必须是布尔值")
    destination = _path_value(path, "path")
    if destination.exists() and not force:
        raise ConfigError(f"配置文件已存在: {destination}")

    source = _example_path()
    template = _read_json(source, "配置模板")
    if not isinstance(template, dict):
        raise ConfigError(f"配置模板 {source} 必须是 JSON 对象")
    if template.get("active_profile") == "v2" and _default_profile_name() == "v2-arm64":
        template["active_profile"] = "v2-arm64"

    # Validate the template as it will be seen after defaults are applied, but
    # write only template fields so XDG-derived paths remain dynamic.
    defaults = _default_config()
    merged = {**defaults, **template}
    for key in _TOOL_KEYS:
        if merged.get(key) is None:
            merged[key] = defaults[key]
    validate_config(_normalize_config(merged))
    content = json.dumps(template, ensure_ascii=False, indent=2) + "\n"

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if force:
            destination.write_text(content, encoding="utf-8")
        else:
            with destination.open("x", encoding="utf-8") as stream:
                stream.write(content)
    except FileExistsError as exc:
        raise ConfigError(f"配置文件已存在: {destination}") from exc
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"无法写入配置文件 {destination}: {exc}") from exc
    return destination


__all__ = [
    "config_init",
    "load_config",
    "load_profile",
    "resolve_config_path",
    "validate_config",
]
