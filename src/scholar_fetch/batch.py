"""Validated serial batch execution for download jobs."""

from __future__ import annotations

import inspect
import json
import stat
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 1
_JOB_KEYS = {"name", "adapter", "args", "dest", "depends_on"}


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


def _validate_jobs(jobs: Any) -> list[dict[str, Any]]:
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
    _execution_order(jobs)
    return jobs


def _execution_order(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a stable topological order, rejecting dependency cycles."""

    remaining = list(jobs)
    completed: set[str] = set()
    ordered: list[dict[str, Any]] = []
    while remaining:
        for index, job in enumerate(remaining):
            if all(dependency in completed for dependency in job.get("depends_on", [])):
                ordered.append(job)
                completed.add(job["name"])
                remaining.pop(index)
                break
        else:
            cyclic = ", ".join(job["name"] for job in remaining)
            raise ValueError(f"batch 依赖存在循环: {cyclic}")
    return ordered


def load_jobs(path: str | Path) -> list[dict[str, Any]]:
    """Load ``{"jobs": [...]}`` and validate names, fields, and dependencies."""

    data = _read_json(path)
    if not isinstance(data, dict) or set(data) != {"jobs"}:
        raise ValueError("batch 文件顶层必须且只能包含 jobs 字段")
    return deepcopy(_validate_jobs(data["jobs"]))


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
    validated = _validate_jobs(deepcopy(jobs))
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
