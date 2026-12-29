"""Portable, offline-validated download plans.

A plan records the preview that was approved by the user.  Applying it never
performs another preview: the saved HF commit or GCS generation is copied into
the execution job before the normal sandboxed transfer is started.
"""

from __future__ import annotations

import base64
import binascii
import inspect
import json
import os
import re
import stat
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Mapping

from . import __version__, output
from .adapters import AdapterSpec, get_adapter

SCHEMA_VERSION = 1

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_COMMIT = re.compile(r"[a-f0-9]{40}\Z")
_GENERATION = re.compile(r"[1-9][0-9]{0,19}\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_GIT_BLOB = re.compile(r"[a-f0-9]{40}\Z")
_PLAN_KEYS = {"schema_version", "app_version", "adapter", "job", "preview", "dest"}


def _text(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.isprintable()
        or value.strip() != value
    ):
        raise ValueError(f"plan 字段 {field} 必须是非空且无首尾空白的字符串")
    return value


def _reject_constant(value: str) -> None:
    raise ValueError(f"plan 包含非标准 JSON 数值 {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"plan 包含重复 JSON 字段 {key!r}")
        result[key] = value
    return result


def _read_json(path: str | Path) -> Any:
    candidate = Path(path)
    try:
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"plan 必须是普通文件 {candidate}")
        text = candidate.read_text(encoding="utf-8")
        return json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except ValueError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取 plan {candidate}: {exc}") from exc


def _json_clone(value: Any, field: str) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"plan 字段 {field} 必须是有效 JSON 值") from exc


def _relative_path(value: Any, field: str, *, directory: bool = False) -> str:
    text = _text(value, field)
    if "\\" in text or "\x00" in text or text.startswith("/"):
        raise ValueError(f"plan 字段 {field} 不是安全的相对路径")
    candidate = text[:-1] if directory and text.endswith("/") else text
    if not candidate or any(part in ("", ".", "..") for part in candidate.split("/")):
        raise ValueError(f"plan 字段 {field} 不是安全的相对路径")
    if candidate.split("/", 1)[0] in (".scholar-fetch", ".cache"):
        raise ValueError(f"plan 字段 {field} 使用保留路径")
    if re.match(r"^[A-Za-z]:", candidate):
        raise ValueError(f"plan 字段 {field} 不能是驱动器路径")
    return text


def _destination(value: Any, *, require_absolute: bool = True) -> str:
    text = _text(value, "dest")
    if "\\" in text or "\x00" in text:
        raise ValueError("plan 字段 dest 不是安全路径")
    raw = Path(text).expanduser()
    if any(part == ".." for part in raw.parts):
        raise ValueError("plan 字段 dest 不能包含 ..")
    if not raw.is_absolute():
        if require_absolute:
            raise ValueError("plan 字段 dest 必须是绝对路径")
        raw = Path.cwd() / raw

    # Do not resolve the destination: doing so would turn an approved symlink
    # into an apparently safe absolute path.  Inspect every existing component
    # instead, including ancestors of a destination that does not exist yet.
    for candidate in reversed((raw, *raw.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"无法检查 plan 目标目录 {candidate}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"plan 字段 dest 含符号链接 {candidate}")

    normalized = Path(os.path.abspath(os.fspath(raw)))
    if normalized == Path(normalized.anchor):
        raise ValueError("plan 字段 dest 不能是文件系统根目录")
    return str(normalized)


def _adapter(value: AdapterSpec | str) -> AdapterSpec:
    if isinstance(value, str):
        return get_adapter(value)
    if not callable(getattr(value, "validate_job", None)) or not callable(
        getattr(value, "default_destination", None)
    ):
        raise ValueError("plan adapter 必须提供 validate_job 和 default_destination")
    return value


def _validate_job(adapter: AdapterSpec, job: Any) -> dict[str, Any]:
    if not isinstance(job, dict):
        raise ValueError("plan 字段 job 必须是对象")
    _text(job.get("source"), "job.source")
    if adapter.name in ("hf", "gcs") and job["source"] != adapter.name:
        raise ValueError(f"plan job.source 与 adapter {adapter.name!r} 不一致")

    files = job.get("files")
    if files is not None:
        if not isinstance(files, list):
            raise ValueError("plan 字段 job.files 必须是数组")
        for index, item in enumerate(files):
            _relative_path(item, f"job.files[{index}]", directory=True)
    for field in ("include", "exclude"):
        patterns = job.get(field)
        if patterns is not None:
            if not isinstance(patterns, list):
                raise ValueError(f"plan 字段 job.{field} 必须是数组或 null")
            for index, pattern in enumerate(patterns):
                text = _text(pattern, f"job.{field}[{index}]")
                if "\\" in text or "\x00" in text or text.startswith("/"):
                    raise ValueError(f"plan 字段 job.{field}[{index}] 无效")
                if any(part == ".." for part in text.split("/")):
                    raise ValueError(f"plan 字段 job.{field}[{index}] 包含路径穿越")

    if adapter.name == "gcs":
        bucket = _text(job.get("bucket"), "job.bucket")
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket)
            or ".." in bucket
        ):
            raise ValueError("plan 字段 job.bucket 无效")
        recursive = job.get("recursive")
        if not isinstance(recursive, bool):
            raise ValueError("plan 字段 job.recursive 必须是布尔值")
        if not (recursive and job.get("object") == ""):
            _relative_path(job.get("object"), "job.object", directory=True)
        if recursive and job.get("generation") is not None:
            raise ValueError("递归 GCS plan 不能固定单个 generation")
    elif adapter.name == "hf":
        repo = _text(job.get("repo"), "job.repo")
        if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", repo) or any(
            part in (".", "..") for part in repo.split("/")
        ):
            raise ValueError("plan 字段 job.repo 无效")

    try:
        adapter.validate_job(job)
    except Exception as exc:
        raise ValueError(f"plan job 未通过 adapter 校验: {exc}") from exc
    return job


def _optional_digest(
    item: dict[str, Any], field: str, pattern: re.Pattern[str]
) -> None:
    if field in item:
        value = item[field]
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ValueError(f"plan 文件字段 {field} 无效")


def _validate_files(preview: dict[str, Any], adapter_name: str) -> list[dict[str, Any]]:
    files = preview.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("plan 字段 preview.files 必须是非空数组")
    paths: list[str] = []
    for index, item in enumerate(files):
        if not isinstance(item, dict):
            raise ValueError(f"plan preview.files[{index}] 必须是对象")
        path = _relative_path(item.get("path"), f"preview.files[{index}].path")
        paths.append(path)
        if "size" in item and (type(item["size"]) is not int or item["size"] < 0):
            raise ValueError(f"plan 文件 {path} 的 size 必须是非负整数")
        _optional_digest(item, "sha256", _SHA256)
        _optional_digest(item, "lfs_sha256", _SHA256)
        _optional_digest(item, "git_blob", _GIT_BLOB)
        if "generation" in item and (
            not isinstance(item["generation"], str)
            or not _GENERATION.fullmatch(item["generation"])
        ):
            raise ValueError(f"plan 文件 {path} 的 generation 无效")
        if "crc32c" in item:
            crc = item["crc32c"]
            try:
                valid = (
                    isinstance(crc, str)
                    and len(base64.b64decode(crc, validate=True)) == 4
                )
            except (binascii.Error, ValueError):
                valid = False
            if not valid:
                raise ValueError(f"plan 文件 {path} 的 crc32c 无效")

    ordered = sorted(paths)
    for left, right in zip(ordered, ordered[1:]):
        if left == right or right.startswith(left + "/"):
            raise ValueError("plan preview.files 含重复路径或文件与目录冲突")
    return files


def _preview_generation(
    preview: dict[str, Any], files: list[dict[str, Any]]
) -> str | None:
    value = preview.get("generation")
    if value is not None and (
        not isinstance(value, str) or not _GENERATION.fullmatch(value)
    ):
        raise ValueError("plan 字段 preview.generation 无效")
    generations = [item.get("generation") for item in files if "generation" in item]
    if value is not None:
        if any(generation != value for generation in generations):
            raise ValueError("plan preview.generation 与文件 generation 不一致")
        return value
    if generations and all(generation == generations[0] for generation in generations):
        return generations[0]
    return None


def _validate_plan(
    data: Any, adapter: AdapterSpec | str | None = None
) -> tuple[dict[str, Any], AdapterSpec]:
    if not isinstance(data, dict):
        raise ValueError("plan 顶层必须是对象")
    if set(data) != _PLAN_KEYS:
        missing = sorted(_PLAN_KEYS - set(data))
        unknown = sorted(set(data) - _PLAN_KEYS, key=str)
        detail = []
        if missing:
            detail.append(f"缺少 {missing}")
        if unknown:
            detail.append(f"未知 {unknown}")
        raise ValueError("plan 字段不完整或不合法: " + ", ".join(detail))
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != SCHEMA_VERSION
    ):
        raise ValueError(f"plan schema_version 必须为 {SCHEMA_VERSION}")
    _text(data.get("app_version"), "app_version")
    name = _text(data.get("adapter"), "adapter")
    if not _NAME.fullmatch(name):
        raise ValueError("plan 字段 adapter 无效")
    spec = _adapter(adapter or name)
    if spec.name != name:
        raise ValueError("plan adapter 与校验器不一致")
    _validate_job(spec, data["job"])
    preview = data["preview"]
    if not isinstance(preview, dict):
        raise ValueError("plan 字段 preview 必须是对象")
    files = _validate_files(preview, name)
    _destination(data["dest"])

    if name == "hf":
        commit = preview.get("commit")
        if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
            raise ValueError("HF plan preview.commit 必须是 40 位提交号")
        revision = data["job"].get("revision")
        if (
            isinstance(revision, str)
            and _COMMIT.fullmatch(revision)
            and revision != commit
        ):
            raise ValueError("HF plan job.revision 与 preview.commit 不一致")
    elif name == "gcs":
        generation = _preview_generation(preview, files)
        requested = data["job"].get("generation")
        if requested is not None and generation != requested:
            raise ValueError("GCS plan job.generation 与 preview 不一致")
        if not data["job"]["recursive"]:
            if len(files) != 1:
                raise ValueError("单对象 GCS plan 必须只有一个预览文件")
            if generation is None:
                raise ValueError("GCS plan 必须固定 generation")
        else:
            for item in files:
                for field in ("size", "generation", "crc32c"):
                    if field not in item:
                        raise ValueError(
                            f"递归 GCS plan 的文件必须包含 {field} 版本固定信息"
                        )
    return data, spec


def _plan_destination(
    adapter: AdapterSpec, job: dict[str, Any], preview: dict[str, Any]
) -> str:
    for source in (job, preview):
        for field in ("dest", "local_dir", "output"):
            value = source.get(field)
            if value is not None:
                return _destination(value, require_absolute=False)
    try:
        default = adapter.default_destination(job)
    except Exception as exc:
        raise ValueError(f"无法确定 plan 默认目标目录: {exc}") from exc
    return _destination(default, require_absolute=False)


def _write_plan(path: str | Path, data: dict[str, Any]) -> Path:
    destination = Path(path)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination


def save_plan(
    adapter: AdapterSpec | str,
    job: dict[str, Any],
    preview_result: dict[str, Any],
    path: str | Path,
) -> Path:
    """Save an approved preview as a schema-version-1 executable plan."""

    spec = _adapter(adapter)
    job_data = _json_clone(job, "job")
    for runtime_only in ("quiet", "verbose", "progress_tty"):
        job_data.pop(runtime_only, None)
    preview = _json_clone(preview_result, "preview")
    data = {
        "schema_version": SCHEMA_VERSION,
        "app_version": __version__,
        "adapter": spec.name,
        "job": job_data,
        "preview": preview,
        "dest": _plan_destination(spec, job_data, preview),
    }
    _validate_plan(data, spec)
    return _write_plan(path, data)


def load_plan(path: str | Path) -> dict[str, Any]:
    """Load and strictly validate a plan without contacting any remote service."""

    data = _read_json(path)
    validated, _ = _validate_plan(data)
    return deepcopy(validated)


def _looks_like_config(name: str) -> bool:
    return name.lower() in ("config", "cfg", "configuration", "site_config")


def _looks_like_adapter(name: str) -> bool:
    return name.lower() in ("adapter", "adapter_name", "service", "name")


def _create_channel(
    factory: Callable[..., Any], adapter: str, config: Mapping[str, Any]
) -> Any:
    """Call the injected factory, supporting its common closure signatures.

    The canonical signature is ``factory(adapter_name, config)``.  A one-argument
    closure is also accepted so CLI integrations can capture profile/work paths.
    """

    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError):
        return factory(adapter, dict(config))

    parameters = list(signature.parameters.values())
    if any(
        parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters
    ):
        return factory(adapter, dict(config))
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        first, second = positional[0].name, positional[1].name
        if _looks_like_config(first) and _looks_like_adapter(second):
            return factory(dict(config), adapter)
        return factory(adapter, dict(config))
    if len(positional) == 1:
        if _looks_like_config(positional[0].name):
            return factory(dict(config))
        return factory(adapter)

    candidates: tuple[tuple[tuple[Any, ...], dict[str, Any]], ...] = (
        ((), {"adapter": adapter, "config": dict(config)}),
        ((), {"service": adapter, "config": dict(config)}),
        ((), {"adapter_name": adapter, "config": dict(config)}),
        ((), {}),
    )
    for args, kwargs in candidates:
        try:
            signature.bind(*args, **kwargs)
        except TypeError:
            continue
        return factory(*args, **kwargs)
    raise TypeError("channel_factory 必须接受 adapter/config 或可调用的闭包")


def apply_plan(
    plan: dict[str, Any],
    channel_factory: Callable[..., Any],
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Execute a validated plan through an injected, ready Channel factory.

    ``channel_factory`` must return an activated and authorized ``Channel``.  No
    preview or metadata-resolution request is made here; the saved version pins
    are copied into the job immediately before ``output.transfer``.
    """

    validated, adapter = _validate_plan(_json_clone(plan, "plan"))
    job = deepcopy(validated["job"])
    job["dry_run"] = False
    if adapter.name == "hf":
        job["revision"] = validated["preview"]["commit"]
    elif adapter.name == "gcs":
        if not job["recursive"]:
            job["generation"] = _preview_generation(
                validated["preview"], validated["preview"]["files"]
            )
        else:
            # Recursive listings have no single generation parameter.  Preserve
            # the approved object versions so a changed prefix cannot silently
            # change what an existing plan executes.
            job["expected_files"] = [
                {
                    key: item[key]
                    for key in ("path", "size", "generation", "crc32c")
                    if key in item
                }
                for item in validated["preview"]["files"]
            ]
    _validate_job(adapter, job)
    channel = _create_channel(channel_factory, adapter.name, config)
    result = output.transfer(channel, job, Path(validated["dest"]))
    if not isinstance(result, dict):
        raise ValueError("output.transfer 必须返回对象")
    return result
