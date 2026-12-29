"""Validated serial batch execution for download jobs."""

from __future__ import annotations

import argparse
import heapq
import inspect
import json
import os
import stat
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, NoReturn

from .adapters import AdapterSpec, get_adapter
from .adapters.base import (
    add_range_options,
    connection_count,
    positive_bytes,
    range_retries,
)
from .errors import ConfigError

SCHEMA_VERSION = 1
_JOB_KEYS = {"name", "adapter", "args", "dest", "depends_on"}
_SCALAR_ARGUMENT_TYPES = (int, float, connection_count, positive_bytes, range_retries)


def _text(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.isprintable()
        or value.strip() != value
    ):
        raise ValueError(f"batch 字段 {field} 必须是非空且无首尾空白的字符串")
    return value


def _reject_constant(value: str) -> None:
    raise ValueError(f"batch 包含非标准 JSON 数值 {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"batch 包含重复 JSON 字段 {key!r}")
        result[key] = value
    return result


def _read_json(path: str | Path) -> Any:
    candidate = Path(path)
    try:
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"batch 文件必须是普通文件 {candidate}")
        return json.loads(
            candidate.read_text(encoding="utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except ValueError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取 batch 文件 {candidate}: {exc}") from exc


def _validate_jobs(jobs: Any, *, check_order: bool = True) -> list[dict[str, Any]]:
    """Validate job fields and dependency references, optionally checking cycles."""

    if not isinstance(jobs, list):
        raise ValueError("batch jobs 必须是数组")
    names: set[str] = set()
    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise ValueError(f"batch jobs[{index}] 必须是对象")
        unknown = sorted(set(job) - _JOB_KEYS, key=str)
        if unknown:
            raise ValueError(f"batch jobs[{index}] 含未知字段 {unknown}")
        for field in ("name", "adapter", "dest"):
            _text(job.get(field), f"jobs[{index}].{field}")
        name = job["name"]
        if name in names:
            raise ValueError(f"batch job 名称重复: {name}")
        names.add(name)
        if not isinstance(job.get("args"), dict):
            raise ValueError(f"batch job {name!r} 的 args 必须是对象")
        dependencies = job.get("depends_on", [])
        if not isinstance(dependencies, list):
            raise ValueError(f"batch job {name!r} 的 depends_on 必须是数组")
        seen: set[str] = set()
        for dependency in dependencies:
            _text(dependency, f"jobs[{index}].depends_on")
            if dependency == name:
                raise ValueError(f"batch job {name!r} 不能依赖自身")
            if dependency in seen:
                raise ValueError(f"batch job {name!r} 的依赖重复: {dependency}")
            seen.add(dependency)

    by_name = {job["name"]: job for job in jobs}
    for job in jobs:
        for dependency in job.get("depends_on", []):
            if dependency not in by_name:
                raise ValueError(
                    f"batch job {job['name']!r} 依赖不存在的 job: {dependency}"
                )
    if check_order:
        _execution_order(jobs)
    return jobs


def _execution_order(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a stable topological order without rescanning remaining jobs."""

    positions = {job["name"]: index for index, job in enumerate(jobs)}
    dependents: list[list[int]] = [[] for _ in jobs]
    pending = [len(job.get("depends_on", [])) for job in jobs]
    for index, job in enumerate(jobs):
        for dependency in job.get("depends_on", []):
            dependents[positions[dependency]].append(index)

    ready = [index for index, count in enumerate(pending) if count == 0]
    heapq.heapify(ready)
    ordered: list[dict[str, Any]] = []
    while ready:
        index = heapq.heappop(ready)
        ordered.append(jobs[index])
        for dependent in dependents[index]:
            pending[dependent] -= 1
            if pending[dependent] == 0:
                heapq.heappush(ready, dependent)

    if len(ordered) != len(jobs):
        cyclic = ", ".join(
            job["name"] for index, job in enumerate(jobs) if pending[index] > 0
        )
        raise ValueError(f"batch 依赖存在循环: {cyclic}")
    return ordered


def load_jobs(path: str | Path) -> list[dict[str, Any]]:
    """Load ``{"jobs": [...]}`` and validate names, fields, and dependencies."""

    data = _read_json(path)
    if not isinstance(data, dict) or set(data) != {"jobs"}:
        raise ValueError("batch 文件顶层必须且只能包含 jobs 字段")
    return deepcopy(_validate_jobs(data["jobs"]))


class _BatchArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


@dataclass(frozen=True)
class _ParserState:
    parser: argparse.ArgumentParser
    actions: tuple[argparse.Action, ...]
    known: frozenset[str]


def _job_parser(adapter: AdapterSpec) -> argparse.ArgumentParser:
    """Build the download argument parser used to validate batch job args."""

    parser = _BatchArgumentParser(add_help=False)
    parser.add_argument("--include", action="append")
    parser.add_argument("--exclude", action="append")
    parser.add_argument("--max-workers", dest="workers", type=int, default=4)
    add_range_options(parser)
    parser.add_argument("--max-files", type=int)
    parser.add_argument("--max-bytes", type=int)
    parser.add_argument("--timeout", type=int)
    parser.add_argument("--sha256", type=str.lower)
    parser.add_argument("--atomic", action="store_true")
    login = parser.add_mutually_exclusive_group()
    login.add_argument("--no-login", dest="no_login", action="store_true")
    login.add_argument("--allow-login", dest="allow_login", action="store_true")
    adapter.configure_parser(parser)
    return parser


def _parser_state(adapter: AdapterSpec) -> _ParserState:
    parser = _job_parser(adapter)
    actions = tuple(parser._actions)
    return _ParserState(
        parser=parser,
        actions=actions,
        known=frozenset(action.dest for action in actions),
    )


def _argument_text(value: Any, action: argparse.Action) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"参数 {action.dest} 必须是 JSON 标量")
    if isinstance(value, str):
        return value
    if action.type in _SCALAR_ARGUMENT_TYPES:
        return str(value)
    raise ValueError(f"参数 {action.dest} 必须是字符串")


def _argument_items(value: Any, action: argparse.Action) -> list[Any]:
    if action.nargs in ("*", "+") or isinstance(action.nargs, int):
        if not isinstance(value, list):
            raise ValueError(f"参数 {action.dest} 必须是数组")
        if isinstance(action.nargs, int) and len(value) != action.nargs:
            raise ValueError(f"参数 {action.dest} 必须包含 {action.nargs} 个值")
        return value
    return [value]


def _parse_adapter_args(
    adapter: AdapterSpec,
    values: dict[str, Any],
    state: _ParserState | None = None,
) -> argparse.Namespace:
    """Parse a JSON args object with the same choices and types as the CLI."""

    if state is None:
        state = _parser_state(adapter)
    unknown = sorted(set(values) - state.known, key=str)
    if unknown:
        raise ValueError(f"未知参数 {unknown}")

    tokens: list[str] = []
    for action in state.actions:
        if action.option_strings:
            continue
        if action.dest not in values or values[action.dest] is None:
            if action.required and action.nargs not in ("*", "?"):
                raise ValueError(f"缺少参数 {action.dest}")
            continue
        items = _argument_items(values[action.dest], action)
        if action.nargs == "+" and not items:
            raise ValueError(f"参数 {action.dest} 不能为空")
        tokens.extend(_argument_text(item, action) for item in items)

    for action in state.actions:
        if not action.option_strings or action.dest not in values:
            continue
        value = values[action.dest]
        if value is None:
            continue
        option = next(
            (item for item in action.option_strings if item.startswith("--")),
            action.option_strings[0],
        )
        if action.nargs == 0:
            if not isinstance(value, bool):
                raise ValueError(f"参数 {action.dest} 必须是布尔值")
            if value is action.const:
                tokens.append(option)
            elif value is not action.default:
                raise ValueError(f"参数 {action.dest} 必须是布尔值")
            continue
        if (
            isinstance(action, argparse._AppendAction)
            or action.nargs in ("*", "+")
            or isinstance(action.nargs, int)
        ):
            if not isinstance(value, list):
                raise ValueError(f"参数 {action.dest} 必须是数组")
            if isinstance(action.nargs, int) and len(value) != action.nargs:
                raise ValueError(f"参数 {action.dest} 必须包含 {action.nargs} 个值")
            if action.nargs == "+" and not value:
                raise ValueError(f"参数 {action.dest} 不能为空")
            if isinstance(action, argparse._AppendAction) and action.nargs is None:
                for item in value:
                    tokens.extend((option, _argument_text(item, action)))
            else:
                tokens.append(option)
                tokens.extend(_argument_text(item, action) for item in value)
        else:
            tokens.extend((option, _argument_text(value, action)))
    return state.parser.parse_args(tokens)


def _destination_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"无法检查目标路径 {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"目标目录不能包含符号链接 {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"目标路径不是目录 {path}")
    return info


def _looks_like_drive(value: str) -> bool:
    return len(value) >= 2 and value[0].isalpha() and value[1] == ":"


def _writable_directory(path: Path, info: os.stat_result) -> bool:
    mode = stat.S_IMODE(info.st_mode)
    return (
        bool(mode & 0o222) and bool(mode & 0o111) and os.access(path, os.W_OK | os.X_OK)
    )


def _validate_destination(value: str) -> Path:
    """Validate a destination without creating it or its metadata directories."""

    if "\\" in value or "\x00" in value:
        raise ValueError("目标目录含不支持的字符")
    if _looks_like_drive(value):
        raise ValueError("目标目录不能是驱动器路径")
    if any(part == ".." for part in Path(value).parts):
        raise ValueError("目标目录不能包含 ..")
    try:
        raw = Path(value).expanduser().absolute()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"目标目录路径无效: {exc}") from exc
    normalized = Path(os.path.abspath(os.fspath(raw)))
    if normalized == Path(normalized.anchor):
        raise ValueError("目标目录不能是文件系统根目录")

    # Match the execution preflight's unnormalized and normalized checks, but
    # only inspect existing components so validation remains read-only.
    for candidate in reversed((raw, *raw.parents)):
        _destination_info(candidate)
    for candidate in reversed((normalized, *normalized.parents)):
        _destination_info(candidate)

    info = _destination_info(normalized)
    if info is None:
        parent = normalized.parent
        while True:
            parent_info = _destination_info(parent)
            if parent_info is not None:
                if not _writable_directory(parent, parent_info):
                    raise ValueError(f"目标目录的父目录不可写 {parent}")
                break
            if parent == parent.parent:
                raise ValueError(f"无法确定目标目录的父目录 {normalized}")
            parent = parent.parent
    else:
        if info.st_uid != os.getuid():
            raise ValueError(f"目标目录不属于当前用户 {normalized}")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError(f"目标目录不可被组或其他用户写入 {normalized}")
        if not _writable_directory(normalized, info):
            raise ValueError(f"目标目录不可写 {normalized}")

    metadata = normalized / ".scholar-fetch"
    try:
        metadata_info = metadata.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ValueError(f"无法检查目标元数据目录 {metadata}: {exc}") from exc
    else:
        if (
            not stat.S_ISDIR(metadata_info.st_mode)
            or metadata_info.st_uid != os.getuid()
            or stat.S_IMODE(metadata_info.st_mode) != 0o700
        ):
            raise ValueError(f"目标元数据目录必须是本人所有的 0700 目录 {metadata}")
    return normalized


def validate_batch(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate batch dependencies, adapter arguments, and destinations offline.

    No channel is created, no credentials are read, and no destination or
    metadata directory is written.  Invalid jobs raise ``ValueError`` (or
    ``ConfigError`` for an unknown adapter) before a result is returned.
    """

    validated = _validate_jobs(deepcopy(jobs), check_order=False)
    ordered = _execution_order(validated)
    parser_states: dict[str, _ParserState] = {}
    items: list[dict[str, Any]] = []
    for job in ordered:
        name = job["name"]
        try:
            adapter = get_adapter(job["adapter"])
        except ConfigError as exc:
            raise ConfigError(f"batch job {name!r}: {exc}") from exc
        state = parser_states.get(adapter.name)
        if state is None:
            state = _parser_state(adapter)
            parser_states[adapter.name] = state
        try:
            namespace = _parse_adapter_args(adapter, job["args"], state)
            item_job = adapter.build_job(namespace)
            item_job["dry_run"] = True
            item_job["quiet"] = False
            item_job["verbose"] = False
            item_job["progress_tty"] = False
            item_job["atomic"] = bool(getattr(namespace, "atomic", False))
            adapter.validate_job(item_job)
        except Exception as exc:
            raise ValueError(f"batch job {name!r} 的 adapter 参数无效: {exc}") from exc
        try:
            destination = _validate_destination(job["dest"])
        except Exception as exc:
            raise ValueError(f"batch job {name!r} 的目标目录无效: {exc}") from exc
        items.append(
            {
                "name": name,
                "adapter": adapter.name,
                "dest": str(destination),
                "depends_on": list(job.get("depends_on", [])),
                "status": "validated",
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "validated": True,
        "status": "success",
        "jobs": items,
    }


def _call_runner(runner: Callable[..., Any], job: dict[str, Any], dry_run: bool) -> Any:
    """Call ``runner(job, dry_run=...)``, allowing simple one-argument runners."""

    try:
        signature = inspect.signature(runner)
    except (TypeError, ValueError):
        return runner(job, dry_run=dry_run)

    candidates: tuple[tuple[tuple[Any, ...], dict[str, Any]], ...] = (
        ((job,), {"dry_run": dry_run}),
        ((job, dry_run), {}),
        ((job,), {}),
    )
    for args, kwargs in candidates:
        try:
            signature.bind(*args, **kwargs)
        except TypeError:
            continue
        return runner(*args, **kwargs)
    raise TypeError("runner 必须接受 job，可选接受 dry_run")


def _failed_result(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False or result.get("success") is False:
        return True
    if result.get("status") in ("failed", "failure", "error"):
        return True
    return "error" in result and result["error"] not in (None, False, "")


def run_batch(
    jobs: list[dict[str, Any]], runner: Callable[..., Any], dry_run: bool = True
) -> dict[str, Any]:
    """Run jobs serially in dependency order and stop at the first failure.

    The injected runner is called as ``runner(job, dry_run=dry_run)`` and must
    honor that flag.  Items after a failure are reported as ``skipped`` without
    invoking the runner.  The returned ``jobs`` list is in execution order.
    """

    if not isinstance(dry_run, bool):
        raise ValueError("batch dry_run 必须是布尔值")
    validated = _validate_jobs(deepcopy(jobs), check_order=False)
    ordered = _execution_order(validated)
    items: list[dict[str, Any]] = []
    failed = False
    for job in ordered:
        if failed:
            items.append({"name": job["name"], "status": "skipped"})
            continue
        try:
            result = _call_runner(runner, job, dry_run)
            if _failed_result(result):
                items.append(
                    {
                        "name": job["name"],
                        "status": "failed",
                        "result": result,
                    }
                )
                failed = True
            else:
                items.append(
                    {"name": job["name"], "status": "success", "result": result}
                )
        except Exception as exc:  # runner errors are batch data, not control flow
            items.append(
                {
                    "name": job["name"],
                    "status": "failed",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                }
            )
            failed = True
    return {
        "schema_version": SCHEMA_VERSION,
        "dry_run": dry_run,
        "status": "failed" if failed else "success",
        "jobs": items,
    }
