"""Create, inspect, and repair reproducible Hugging Face runtimes.

The managed runtime is deliberately independent from the Python environment that
runs scholar-fetch.  Its location is derived from the bundled lock file, so a
lock update selects a new cache entry instead of mutating an older one.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess as sp
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigError

LOCK_PATH = Path(__file__).resolve().parent / "data" / "requirements-hf.lock"
MARKER_NAME = ".scholar-fetch-hf-runtime.json"
_SCHEMA_VERSION = 1
_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")
_HASH_RE = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")
_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

_VERIFY_CODE = r"""
import importlib.metadata as metadata
import json
import platform
import sys

import huggingface_hub
from packaging.requirements import Requirement

requirements = [Requirement(raw) for raw in json.loads(sys.argv[1])]
missing = []
mismatched = {}
versions = {}
for requirement in requirements:
    if requirement.marker is not None and not requirement.marker.evaluate():
        continue
    try:
        actual = metadata.version(requirement.name)
    except metadata.PackageNotFoundError:
        missing.append(requirement.name)
        continue
    versions[requirement.name] = actual
    if actual not in requirement.specifier:
        mismatched[requirement.name] = {
            "expected": str(requirement.specifier),
            "actual": actual,
        }
print(json.dumps({
    "version": huggingface_hub.__version__,
    "python_version": platform.python_version(),
    "packages": versions,
    "missing": missing,
    "mismatched": mismatched,
}))
"""


@dataclass(frozen=True)
class _Lock:
    path: Path
    sha256: str
    requirements: tuple[str, ...]
    hub_version: str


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


def _normalise_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_lock(text: str) -> tuple[str, ...]:
    requirements: list[str] = []
    current: str | None = None
    has_hash = False

    def finish() -> None:
        nonlocal current, has_hash
        if current is None:
            return
        if not has_hash:
            raise ConfigError(f"HF runtime 锁文件缺少 SHA-256: {current}")
        requirements.append(current)
        current = None
        has_hash = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1].isspace():
            if current is not None and _HASH_RE.fullmatch(stripped):
                has_hash = True
            continue
        if stripped.startswith("-"):
            raise ConfigError(f"HF runtime 锁文件包含不支持选项: {stripped}")
        match = _PIN_RE.match(stripped)
        if match is None or "*" in match.group(2):
            raise ConfigError(f"HF runtime 锁文件不是精确版本固定: {stripped}")
        finish()
        current = stripped.removesuffix("\\").strip()
        has_hash = False
    finish()
    if not requirements:
        raise ConfigError("HF runtime 锁文件为空")
    return tuple(requirements)


def _load_lock() -> _Lock:
    try:
        raw = LOCK_PATH.read_bytes()
    except OSError as exc:
        raise ConfigError(f"无法读取 HF runtime 锁文件 {LOCK_PATH}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise ConfigError(f"HF runtime 锁文件不是 UTF-8: {LOCK_PATH}") from exc
    requirements = _parse_lock(text)
    hub_versions: list[str] = []
    for item in requirements:
        match = _PIN_RE.match(item)
        if match and _normalise_name(match.group(1)) == "huggingface-hub":
            hub_versions.append(match.group(2))
    if len(hub_versions) != 1:
        raise ConfigError("HF runtime 锁文件必须精确固定一个 huggingface_hub 版本")
    return _Lock(
        path=LOCK_PATH,
        sha256=hashlib.sha256(raw).hexdigest(),
        requirements=requirements,
        hub_version=hub_versions[0],
    )


def _explicit_prefix(config: Mapping[str, Any]) -> Path | None:
    value = config.get("hf_prefix")
    if value is None:
        return None
    return _path_value(value, "hf_prefix")


def _managed_paths(config: Mapping[str, Any], lock: _Lock) -> tuple[Path, Path]:
    cache_dir = _path_value(config.get("cache_dir"), "cache_dir")
    root = cache_dir / "runtimes" / "hf" / lock.sha256
    prefix = root / "venv"
    return prefix, prefix / MARKER_NAME


def _base_python() -> Path:
    """Prefer the system Python so native modules match system OpenSSL."""

    candidate = Path("/usr/bin/python3")
    if candidate.is_file() and os.access(candidate, os.X_OK):
        try:
            version = sp.check_output(
                [
                    str(candidate),
                    "-I",
                    "-c",
                    "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
                ],
                text=True,
                timeout=10,
                env=_subprocess_env(),
            ).strip()
            major, minor = (int(part) for part in version.split(".", 1))
            if (major, minor) >= (3, 10):
                return candidate
        except (OSError, sp.SubprocessError, ValueError):
            pass
    return Path(sys.executable)


def _python(prefix: Path) -> Path:
    executable = prefix / "bin" / "python3"
    try:
        usable = executable.is_file() and os.access(executable, os.X_OK)
    except OSError as exc:
        raise ConfigError(f"无法检查 HF Python {executable}: {exc}") from exc
    if not usable:
        raise ConfigError(f"HF Python 不可用: {executable}")
    return executable


def _timeout(config: Mapping[str, Any], *, install: bool = False) -> float:
    value = config.get("http_timeout", 60)
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError("http_timeout 必须是正数") from exc
    if timeout <= 0 or timeout == float("inf") or timeout != timeout:
        raise ConfigError("http_timeout 必须是正数")
    return max(300.0, timeout) if install else timeout


def _subprocess_env() -> dict[str, str]:
    env = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": os.path.expanduser("~"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_PROXY": os.environ.get("NO_PROXY", "*"),
        "no_proxy": os.environ.get("no_proxy", os.environ.get("NO_PROXY", "*")),
        "PYTHONNOUSERSITE": "1",
    }
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        if name in os.environ:
            env[name] = os.environ[name]
    # Preserve explicitly configured package indexes. Hashes in the lock file
    # remain mandatory, so a mirror cannot silently substitute different bytes.
    for name in (
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_TRUSTED_HOST",
        "PIP_NO_CACHE_DIR",
        "UV_DEFAULT_INDEX",
        "UV_INDEX",
        "UV_EXTRA_INDEX_URL",
    ):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def _detail(stdout: Any, stderr: Any) -> str:
    output = stderr if stderr else stdout
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    if not isinstance(output, str):
        return ""
    output = _URL_RE.sub("<url>", output).strip()
    if not output:
        return ""
    return "\n" + output[-1200:]


def _run(command: list[str], *, label: str, timeout: float) -> sp.CompletedProcess[str]:
    try:
        return sp.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_subprocess_env(),
            stdin=sp.DEVNULL,
        )
    except sp.TimeoutExpired as exc:
        raise ConfigError(f"{label}超时（{timeout:g} 秒）") from exc
    except sp.CalledProcessError as exc:
        raise ConfigError(
            f"{label}失败（退出码 {exc.returncode}）{_detail(exc.stdout, exc.stderr)}"
        ) from exc
    except OSError as exc:
        raise ConfigError(f"无法执行{label}: {exc}") from exc


def _verify_prefix(prefix: Path, lock: _Lock, timeout: float) -> dict[str, Any]:
    executable = _python(prefix)
    completed = _run(
        [
            str(executable),
            "-I",
            "-c",
            _VERIFY_CODE,
            json.dumps(lock.requirements),
        ],
        label="HF runtime 导入校验",
        timeout=timeout,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise ConfigError("HF runtime 导入校验没有返回版本信息")
    try:
        result = json.loads(lines[-1])
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ConfigError("HF runtime 导入校验返回了无效 JSON") from exc
    if not isinstance(result, dict):
        raise ConfigError("HF runtime 导入校验返回了无效结果")
    version = result.get("version")
    if version != lock.hub_version:
        raise ConfigError(
            "HF runtime 版本不符: "
            f"expected {lock.hub_version}, actual {version or 'unknown'}"
        )
    missing = result.get("missing")
    mismatched = result.get("mismatched")
    if missing:
        raise ConfigError(f"HF runtime 缺少依赖: {missing}")
    if mismatched:
        raise ConfigError(f"HF runtime 依赖版本不符: {mismatched}")
    packages = result.get("packages")
    if not isinstance(packages, dict):
        raise ConfigError("HF runtime 导入校验缺少依赖版本信息")
    return result


def _read_marker(path: Path, lock: _Lock) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"无法读取 HF runtime marker {path}: {exc}") from exc
    try:
        marker = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ConfigError(f"HF runtime marker 不是有效 JSON: {path}") from exc
    if not isinstance(marker, dict):
        raise ConfigError(f"HF runtime marker 必须是 JSON 对象: {path}")
    if marker.get("schema_version") != _SCHEMA_VERSION:
        raise ConfigError(f"HF runtime marker 版本不符: {path}")
    if marker.get("lock_sha256") != lock.sha256:
        raise ConfigError(f"HF runtime marker 锁文件摘要不符: {path}")
    if marker.get("huggingface_hub") != lock.hub_version:
        raise ConfigError(f"HF runtime marker huggingface_hub 版本不符: {path}")
    return marker


def _write_marker(
    path: Path, lock: _Lock, installer: str, verification: Mapping[str, Any]
) -> None:
    marker = {
        "schema_version": _SCHEMA_VERSION,
        "lock_sha256": lock.sha256,
        "huggingface_hub": lock.hub_version,
        "installer": installer,
        "python_version": verification.get("python_version"),
    }
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(
            json.dumps(marker, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"无法写入 HF runtime marker {path}: {exc}") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
    except OSError as exc:
        raise ConfigError(f"无法删除 HF runtime {path}: {exc}") from exc


@contextmanager
def _runtime_lock(prefix: Path) -> Iterator[None]:
    try:
        prefix.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stream = (prefix.parent / ".runtime.lock").open("a+b")
    except OSError as exc:
        raise ConfigError(
            f"无法创建 HF runtime 缓存目录 {prefix.parent}: {exc}"
        ) from exc
    with stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            raise ConfigError(
                f"无法锁定 HF runtime 缓存 {prefix.parent}: {exc}"
            ) from exc
        try:
            yield
        finally:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _install_with_uv(
    uv: str, prefix: Path, lock: _Lock, config: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    timeout = _timeout(config, install=True)
    _run(
        [uv, "venv", "--python", str(_base_python()), str(prefix)],
        label="uv 创建 HF runtime",
        timeout=timeout,
    )
    _run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(_python(prefix)),
            "--require-hashes",
            "-r",
            str(lock.path),
        ],
        label="uv 安装 HF runtime",
        timeout=timeout,
    )
    return "uv", _verify_prefix(prefix, lock, _timeout(config))


def _install_with_pip(
    prefix: Path, lock: _Lock, config: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    _run(
        [str(_base_python()), "-m", "venv", str(prefix)],
        label="venv 创建 HF runtime",
        timeout=_timeout(config, install=True),
    )
    executable = _python(prefix)
    _run(
        [
            str(executable),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--require-hashes",
            "--no-input",
            "-r",
            str(lock.path),
        ],
        label="pip 安装 HF runtime",
        timeout=_timeout(config, install=True),
    )
    return "pip", _verify_prefix(prefix, lock, _timeout(config))


def _install(
    prefix: Path, lock: _Lock, config: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    uv = shutil.which("uv")
    uv_error: ConfigError | None = None
    if uv:
        try:
            return _install_with_uv(uv, prefix, lock, config)
        except ConfigError as exc:
            uv_error = exc
            _remove_path(prefix)
    try:
        return _install_with_pip(prefix, lock, config)
    except ConfigError as exc:
        _remove_path(prefix)
        if uv_error is not None:
            raise ConfigError(f"{uv_error}; pip 回退失败: {exc}") from exc
        raise


def _ensure_locked(
    config: Mapping[str, Any], lock: _Lock, explicit: Path | None
) -> Path:
    if explicit is not None:
        _verify_prefix(explicit, lock, _timeout(config))
        return explicit

    prefix, marker_path = _managed_paths(config, lock)
    if prefix.exists():
        marker = _read_marker(marker_path, lock) if marker_path.exists() else None
        verification = _verify_prefix(prefix, lock, _timeout(config))
        if marker is None:
            _write_marker(marker_path, lock, "adopted", verification)
        return prefix

    try:
        installer, verification = _install(prefix, lock, config)
        _write_marker(marker_path, lock, installer, verification)
    except ConfigError:
        _remove_path(prefix)
        raise
    return prefix


def ensure_hf_runtime(config: Mapping[str, Any]) -> Path:
    """Return a verified HF prefix, creating the locked cache entry if needed."""

    lock = _load_lock()
    explicit = _explicit_prefix(config)
    if explicit is not None:
        _verify_prefix(explicit, lock, _timeout(config))
        return explicit
    prefix, _ = _managed_paths(config, lock)
    with _runtime_lock(prefix):
        return _ensure_locked(config, lock, None)


def hf_runtime_status(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return runtime status without creating or modifying a runtime."""

    lock = _load_lock()
    explicit = _explicit_prefix(config)
    managed = explicit is None
    if explicit is not None:
        prefix = explicit
        marker_path: Path | None = None
    else:
        prefix, marker_path = _managed_paths(config, lock)
    result: dict[str, Any] = {
        "status": "missing",
        "managed": managed,
        "prefix": str(prefix),
        "marker": str(marker_path) if marker_path is not None else None,
        "lock": str(lock.path),
        "lock_sha256": lock.sha256,
        "huggingface_hub": lock.hub_version,
    }
    if managed and not prefix.exists():
        return result
    try:
        if marker_path is not None and marker_path.exists():
            marker = _read_marker(marker_path, lock)
            result["installer"] = marker.get("installer")
        verification = _verify_prefix(prefix, lock, _timeout(config))
    except ConfigError as exc:
        result["status"] = "broken"
        result["error"] = str(exc)
        return result
    result.update(
        status="ready",
        installed_huggingface_hub=verification["version"],
        python_version=verification.get("python_version"),
    )
    return result


def repair_hf_runtime(config: Mapping[str, Any]) -> Path:
    """Rebuild a managed runtime, or re-verify an explicitly configured prefix."""

    lock = _load_lock()
    explicit = _explicit_prefix(config)
    if explicit is not None:
        _verify_prefix(explicit, lock, _timeout(config))
        return explicit
    prefix, _ = _managed_paths(config, lock)
    with _runtime_lock(prefix):
        _remove_path(prefix)
        return _ensure_locked(config, lock, None)


__all__ = ["ensure_hf_runtime", "hf_runtime_status", "repair_hf_runtime"]
