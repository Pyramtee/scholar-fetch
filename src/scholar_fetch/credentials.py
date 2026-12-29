"""Campus credential storage without implicit plaintext fallback.

The module deliberately has no import-time side effects: Python keyring is
optional, secret-tool is invoked only for a requested operation, and files are
opened only after their ownership and permissions have been checked.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess as sp
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .errors import ConfigError

_BACKENDS = ("auto", "keyring", "secret-tool", "file", "none")
_BACKEND_OVERRIDES = _BACKENDS
_PROVIDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_CREDENTIAL_BYTES = 16384
_SECRET_TOOL_TIMEOUT = 15

# Kept as a module attribute so applications and tests can supply an optional
# keyring implementation without installing it globally.
keyring: Any = None


class _BackendUnavailable(Exception):
    """An optional backend failed without exposing its exception details."""


@dataclass(frozen=True)
class _Selection:
    requested: str
    selected: str | None
    source: str
    credential_file: Path
    credential_file_source: str
    detail: str | None = None
    keyring_available: bool = False
    secret_tool_path: str | None = None

    @property
    def available(self) -> bool:
        return self.selected not in (None, "none")


def _provider_service(provider: str) -> str:
    if not isinstance(provider, str) or not _PROVIDER.fullmatch(provider):
        raise ConfigError("provider 必须是有效的校园 provider 名称")
    return f"scholar-fetch:campus:{provider}"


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
        path = Path(raw).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"{field} 路径无效: {exc}") from exc
    if not path.name:
        raise ConfigError(f"{field} 必须是文件路径")
    return path


def _default_config_dir() -> Path:
    value = os.environ.get("XDG_CONFIG_HOME")
    try:
        base = Path(value).expanduser() if value else Path.home() / ".config"
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"无法确定配置目录: {exc}") from exc
    return base / "scholar-fetch"


def _config_dir(config: Mapping[str, Any]) -> Path:
    value = config.get("config_dir")
    if value is None:
        return _default_config_dir()
    return _path_value(value, "config_dir")


def _campus(config: Mapping[str, Any]) -> Mapping[str, Any]:
    campus = config.get("campus", {})
    if not isinstance(campus, Mapping):
        raise ConfigError("campus 必须是配置对象")
    return campus


def _store_setting(
    config: Mapping[str, Any], key: str, default: str
) -> tuple[str, str]:
    campus = _campus(config)
    if campus.get(key) is not None:
        return campus[key], "campus"
    if config.get(key) is not None:
        return config[key], "config"
    return default, "default"


def _credential_path(config: Mapping[str, Any]) -> tuple[Path, str]:
    campus = _campus(config)
    # ``credentials_file`` was used by the first Fudan provider.  Keep it as a
    # read/write alias while preferring the campus-neutral spelling.
    for key, source in (
        ("credential_file", "campus.credential_file"),
        ("credentials_file", "campus.credentials_file"),
    ):
        if campus.get(key) is not None:
            return _path_value(campus[key], source), source
    if config.get("credential_file") is not None:
        return _path_value(
            config["credential_file"], "credential_file"
        ), "credential_file"
    return _config_dir(config) / "uis.json", "default"


def _python_keyring() -> Any | None:
    module = keyring
    if module is None:
        try:
            import keyring as imported_keyring
        except Exception:
            return None
        module = imported_keyring
    try:
        backend = module.get_keyring()
    except Exception:
        return None
    if backend is None:
        return None
    backend_type = type(backend)
    if backend_type.__module__.startswith(
        ("keyring.backends.fail", "keyring.backends.null")
    ):
        return None
    return module


def _secret_tool_path() -> str | None:
    try:
        return shutil.which("secret-tool")
    except OSError:
        return None


def _select_backend(
    config: Mapping[str, Any], backend: str | None = None
) -> _Selection:
    if not isinstance(config, Mapping):
        raise ConfigError("配置必须是 JSON 对象")
    if backend is None:
        override = config.get("_credential_backend")
        if override is not None:
            if override not in _BACKEND_OVERRIDES:
                raise ConfigError("backend 必须是 auto/keyring/secret-tool/file/none")
            requested, source = override, "argument"
        else:
            requested, source = _store_setting(config, "credential_store", "auto")
            if requested not in _BACKENDS:
                raise ConfigError(
                    "credential_store 必须是 auto/keyring/secret-tool/file/none"
                )
    else:
        if backend not in _BACKEND_OVERRIDES:
            raise ConfigError("backend 必须是 auto/keyring/secret-tool/file/none")
        requested, source = backend, "argument"
    path, path_source = _credential_path(config)

    keyring_available = False
    secret_tool: str | None = None
    if requested in ("auto", "keyring"):
        keyring_available = _python_keyring() is not None
    if requested in ("auto", "secret-tool"):
        secret_tool = _secret_tool_path()

    if requested == "none":
        return _Selection(
            requested=requested,
            selected="none",
            source=source,
            credential_file=path,
            credential_file_source=path_source,
            detail="凭据存储已禁用 (none)",
        )
    if requested == "file":
        return _Selection(
            requested=requested,
            selected="file",
            source=source,
            credential_file=path,
            credential_file_source=path_source,
        )
    if requested == "secret-tool":
        if secret_tool:
            return _Selection(
                requested=requested,
                selected="secret-tool",
                source=source,
                credential_file=path,
                credential_file_source=path_source,
                secret_tool_path=secret_tool,
            )
        return _Selection(
            requested=requested,
            selected=None,
            source=source,
            credential_file=path,
            credential_file_source=path_source,
            detail="secret-tool 不可用",
        )
    if requested == "keyring":
        if keyring_available:
            return _Selection(
                requested=requested,
                selected="keyring",
                source=source,
                credential_file=path,
                credential_file_source=path_source,
                keyring_available=True,
            )
        return _Selection(
            requested=requested,
            selected=None,
            source=source,
            credential_file=path,
            credential_file_source=path_source,
            detail="Python keyring 不可用",
        )

    if keyring_available:
        return _Selection(
            requested=requested,
            selected="keyring",
            source=source,
            credential_file=path,
            credential_file_source=path_source,
            keyring_available=True,
            secret_tool_path=secret_tool,
        )
    if secret_tool:
        return _Selection(
            requested=requested,
            selected="secret-tool",
            source=source,
            credential_file=path,
            credential_file_source=path_source,
            secret_tool_path=secret_tool,
        )
    return _Selection(
        requested=requested,
        selected=None,
        source=source,
        credential_file=path,
        credential_file_source=path_source,
        detail="Python keyring 和 secret-tool 均不可用；auto 不会回退到明文文件",
    )


_KEYRING_INSTALL = "python3 -m pip install -e '.[auth]'"
_KEYSTORE_PACKAGES = (
    "sudo apt-get install libsecret-tools libsecret-1-0 gnome-keyring",
    "sudo dnf install libsecret gnome-keyring",
)


def _selection_status(selection: _Selection) -> dict[str, Any]:
    return {
        "backend": selection.requested,
        "selected": selection.selected,
        "available": selection.available,
        "source": selection.source,
        "credential_file": str(selection.credential_file),
        "credential_file_source": selection.credential_file_source,
        "detail": selection.detail,
    }


def _install_hints(status: Mapping[str, Any]) -> dict[str, Any]:
    selected = status.get("selected")
    return {
        "keyring": {
            "available": selected == "keyring",
            "command": _KEYRING_INSTALL,
        },
        "secret-tool": {
            "available": selected == "secret-tool",
            "commands": list(_KEYSTORE_PACKAGES),
        },
    }


def _recommendation(status: Mapping[str, Any]) -> str | None:
    requested = status.get("backend")
    selected = status.get("selected")
    if status.get("available"):
        if selected == "file":
            return "file 会以明文保存密码；建议改用 keyring 或 secret-tool"
        return None
    if requested == "auto":
        return "auto 不会回退到明文文件；请安装 keyring 或 secret-tool 后重试"
    if requested == "keyring":
        return f"请安装 Python keyring（{_KEYRING_INSTALL}）或显式选择 auto"
    if requested == "secret-tool":
        return "请安装 secret-tool，或显式选择 auto/keyring"
    if requested == "none":
        return "凭据存储已禁用；自动 provider 需要 keyring 或 secret-tool"
    return "请安装 keyring 或 secret-tool 后重试"


def _backend_error(selection: _Selection) -> str:
    status = _selection_status(selection)
    message = str(status.get("detail") or "没有可用的凭据存储后端")
    recommendation = _recommendation(status)
    if recommendation:
        if "不会回退到明文文件" in message:
            recommendation = recommendation.replace("auto 不会回退到明文文件；", "")
        message = f"{message}；{recommendation}"
    return message


def _require_backend(
    config: Mapping[str, Any], backend: str | None = None
) -> _Selection:
    selection = _select_backend(config, backend)
    if not selection.available:
        raise ConfigError(_backend_error(selection))
    return selection


def credential_backend_status(
    config: Mapping[str, Any], backend: str | None = None
) -> dict[str, Any]:
    """Return non-secret backend diagnostics without reading any credential."""

    return _selection_status(_select_backend(config, backend))


def backend_install_hints(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return backend diagnostics and commands for installing secure stores."""

    status = credential_backend_status(config)
    return {
        **status,
        "install_hints": _install_hints(status),
        "recommendation": _recommendation(status),
    }


def require_backend(
    config: Mapping[str, Any], backend: str | None = None
) -> dict[str, Any]:
    """Require an available credential backend without reading credentials."""

    selection = _select_backend(config, backend)
    if not selection.available:
        raise ConfigError(_backend_error(selection))
    return _selection_status(selection)


def setup_backend(
    config: Mapping[str, Any], backend: str | None = None
) -> dict[str, Any]:
    """Preflight credential setup and return actionable, non-secret guidance."""

    if backend is None:
        # Use the public status hook so applications can supply their own
        # backend diagnostics without changing setup orchestration.
        status = credential_backend_status(config)
        if not status.get("available"):
            raise ConfigError(_backend_error(_select_backend(config)))
    else:
        selection = _select_backend(config, backend)
        status = _selection_status(selection)
        if not status["available"]:
            raise ConfigError(_backend_error(selection))
    return {
        **status,
        "status": "ready",
        "install_hints": _install_hints(status),
        "recommendation": _recommendation(status),
    }


def _validate_credential_values(account: Any, password: Any) -> tuple[str, str]:
    if not isinstance(account, str) or not account:
        raise ConfigError("account 必须是非空字符串")
    if not isinstance(password, str) or not password:
        raise ConfigError("password 必须是非空字符串")
    try:
        account.encode("utf-8")
        password.encode("utf-8")
    except UnicodeError:
        raise ConfigError("account 和 password 必须是有效 UTF-8 字符串") from None
    return account, password


def _encode_payload(account: str, password: str) -> str:
    payload = json.dumps(
        {"account": account, "password": password},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(payload.encode("utf-8")) > _MAX_CREDENTIAL_BYTES:
        raise ConfigError("凭据载荷过大")
    return payload


def _decode_payload(raw: Any) -> dict[str, str]:
    if not isinstance(raw, str):
        raise ConfigError("凭据载荷无效")
    try:
        size = len(raw.encode("utf-8"))
    except UnicodeError:
        raise ConfigError("凭据载荷不是有效 UTF-8") from None
    if size > _MAX_CREDENTIAL_BYTES:
        raise ConfigError("凭据载荷过大")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ConfigError("凭据载荷不是有效 JSON") from None
    if not isinstance(data, dict):
        raise ConfigError("凭据载荷必须是 JSON 对象")
    account = data.get("account")
    password = data.get("password")
    account, password = _validate_credential_values(account, password)
    return {"account": account, "password": password}


def _check_account(payload: dict[str, str], account: str | None) -> dict[str, str]:
    if account is not None:
        if not isinstance(account, str) or not account:
            raise ConfigError("account 必须是非空字符串")
        if payload["account"] != account:
            raise ConfigError("指定 account 与已保存的校园凭据不一致")
    return payload


def _keyring_operation(
    operation: Literal["load", "store", "delete"], service: str, payload: str | None
) -> str | None:
    module = _python_keyring()
    if module is None:
        raise _BackendUnavailable
    try:
        if operation == "load":
            return module.get_password(service, "credentials")
        if operation == "store":
            if payload is None:
                raise _BackendUnavailable
            module.set_password(service, "credentials", payload)
            return None
        try:
            module.delete_password(service, "credentials")
        except Exception as exc:
            # Keyring uses this exception for an absent entry.  Deletion stays
            # idempotent, while other backend failures still trigger auto's
            # secret-tool fallback.
            if type(exc).__name__ == "PasswordDeleteError":
                return None
            raise
        return None
    except _BackendUnavailable:
        raise
    except Exception as exc:
        raise _BackendUnavailable from exc


def _secret_tool_operation(
    operation: Literal["load", "store", "delete"],
    executable: str,
    service: str,
    payload: str | None,
) -> str | None:
    attributes = ["service", service, "username", "credentials"]
    if operation == "store":
        if payload is None:
            raise _BackendUnavailable
        command = [executable, "store", f"--label={service}", *attributes]
    elif operation == "load":
        command = [executable, "lookup", *attributes]
    else:
        command = [executable, "clear", *attributes]

    try:
        result = sp.run(
            command,
            input=payload if operation == "store" else None,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_SECRET_TOOL_TIMEOUT,
            start_new_session=True,
        )
    except (OSError, sp.SubprocessError):
        raise ConfigError("secret-tool 凭据后端不可用") from None

    if result.returncode == 0:
        if operation == "load":
            return result.stdout if result.stdout else None
        return None
    if (
        operation in ("load", "delete")
        and result.returncode == 1
        and not result.stdout
        and not (result.stderr or "").strip()
    ):
        return None
    # Never include stdout/stderr here: a broken backend may echo the payload.
    raise ConfigError("secret-tool 凭据操作失败")


def _check_parent(info: os.stat_result, path: Path) -> None:
    if not (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise ConfigError(f"凭据父目录必须是本人所有的 0700 目录: {path}")


def _check_file(info: os.stat_result, path: Path) -> None:
    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        raise ConfigError(f"凭据必须是本人所有的 0700 普通单链接文件: {path}")


def _open_parent(path: Path, *, create: bool) -> int:
    parent = path.parent
    if create:
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"无法创建凭据父目录 {parent}: {exc}") from exc
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(parent, flags)
    except OSError as exc:
        raise ConfigError(f"无法打开凭据父目录 {parent}: {exc}") from exc
    try:
        _check_parent(os.fstat(descriptor), parent)
    except Exception:
        os.close(descriptor)
        raise
    return descriptor


def read_credentials_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read a legacy 0700 JSON credential file without following links."""

    credential_path = _path_value(path, "凭据文件")
    parent_fd = _open_parent(credential_path, create=False)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            descriptor = os.open(credential_path.name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise ConfigError(f"无法读取凭据文件 {credential_path}: {exc}") from exc
        try:
            stream = os.fdopen(descriptor, "rb")
        except Exception:
            os.close(descriptor)
            raise
        with stream:
            _check_file(os.fstat(stream.fileno()), credential_path)
            raw = stream.read(_MAX_CREDENTIAL_BYTES + 1)
        if len(raw) > _MAX_CREDENTIAL_BYTES:
            raise ConfigError("凭据文件过大")
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            raise ConfigError(f"凭据文件 {credential_path} 不是有效 UTF-8") from None
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            raise ConfigError(f"凭据文件 {credential_path} 不是有效 JSON") from None
        if not isinstance(data, dict):
            raise ConfigError("凭据文件必须是 JSON 对象")
        account = data.get("account")
        password = data.get("password")
        account, password = _validate_credential_values(account, password)
        return {"account": account, "password": password}
    except OSError as exc:
        raise ConfigError(f"无法读取凭据文件 {credential_path}: {exc}") from exc
    finally:
        os.close(parent_fd)


def _write_credentials_file(path: Path, payload: str) -> None:
    parent_fd = _open_parent(path, create=True)
    temporary: str | None = None
    descriptor: int | None = None
    try:
        try:
            existing = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            _check_file(existing, path)

        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        for _attempt in range(10):
            candidate = f".scholar-fetch-{secrets.token_hex(12)}.tmp"
            try:
                descriptor = os.open(candidate, flags, 0o700, dir_fd=parent_fd)
                temporary = candidate
                break
            except FileExistsError:
                continue
        if descriptor is None or temporary is None:
            raise ConfigError("无法创建临时凭据文件")

        os.fchmod(descriptor, 0o700)
        _check_file(os.fstat(descriptor), path)
        try:
            stream = os.fdopen(descriptor, "w", encoding="utf-8", newline="\n")
        except Exception:
            os.close(descriptor)
            raise
        descriptor = None
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(
            temporary,
            path.name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        temporary = None
    except ConfigError:
        raise
    except OSError as exc:
        raise ConfigError(f"无法写入凭据文件 {path}: {exc}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=parent_fd)
            except OSError:
                pass
        os.close(parent_fd)


def _delete_credentials_file(path: Path) -> None:
    parent_fd = _open_parent(path, create=False)
    try:
        try:
            info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ConfigError(f"无法检查凭据文件 {path}: {exc}") from exc
        _check_file(info, path)
        try:
            os.unlink(path.name, dir_fd=parent_fd)
        except OSError as exc:
            raise ConfigError(f"无法删除凭据文件 {path}: {exc}") from exc
    finally:
        os.close(parent_fd)


def _file_operation(
    operation: Literal["load", "store", "delete"], path: Path, payload: str | None
) -> str | None:
    if operation == "load":
        credentials = read_credentials_file(path)
        return _encode_payload(credentials["account"], credentials["password"])
    if operation == "store":
        if payload is None:
            raise _BackendUnavailable
        _write_credentials_file(path, payload)
        return None
    _delete_credentials_file(path)
    return None


def _execute(
    provider: str,
    operation: Literal["load", "store", "delete"],
    config: Mapping[str, Any],
    payload: str | None = None,
    backend: str | None = None,
) -> str | None:
    service = _provider_service(provider)
    selection = _require_backend(config, backend)
    try:
        if selection.selected == "keyring":
            return _keyring_operation(operation, service, payload)
        if selection.selected == "secret-tool":
            if selection.secret_tool_path is None:
                raise ConfigError("secret-tool 凭据后端不可用")
            return _secret_tool_operation(
                operation, selection.secret_tool_path, service, payload
            )
        if selection.selected == "file":
            return _file_operation(operation, selection.credential_file, payload)
        raise ConfigError("没有可用的凭据存储后端")
    except _BackendUnavailable:
        if selection.requested == "auto" and selection.selected == "keyring":
            executable = _secret_tool_path()
            if executable:
                return _secret_tool_operation(operation, executable, service, payload)
        backend = selection.selected or selection.requested
        raise ConfigError(f"{backend} 凭据后端不可用") from None


def store_credentials(
    provider: str,
    account: str,
    password: str,
    config: Mapping[str, Any],
    backend: str | None = None,
) -> None:
    """Store one credential for a provider, replacing any previous entry."""

    _validate_credential_values(account, password)
    _execute(
        provider,
        "store",
        config,
        _encode_payload(account, password),
        backend,
    )


def load_credentials(
    provider: str,
    config: Mapping[str, Any],
    account: str | None = None,
    backend: str | None = None,
) -> dict[str, str]:
    """Load a credential, optionally requiring its account to match."""

    raw = _execute(provider, "load", config, backend=backend)
    if raw is None:
        raise ConfigError(f"未保存 {provider} 的校园凭据")
    return _check_account(_decode_payload(raw), account)


def delete_credentials(
    provider: str,
    config: Mapping[str, Any],
    account: str | None = None,
    backend: str | None = None,
) -> None:
    """Delete a provider credential; absent entries are ignored."""

    if account is not None:
        load_credentials(provider, config, account, backend=backend)
    _execute(provider, "delete", config, backend=backend)


__all__ = [
    "backend_install_hints",
    "credential_backend_status",
    "delete_credentials",
    "load_credentials",
    "read_credentials_file",
    "require_backend",
    "setup_backend",
    "store_credentials",
]
