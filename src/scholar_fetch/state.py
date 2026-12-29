"""Read-only cache accounting and conservative filesystem cleanup.

The cleanup helpers in this module deliberately operate on an allowlist of
reconstructible paths.  They never traverse a symlink and never select a
manifest or a published output file for deletion.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import shutil
import stat
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import output, runtime
from .packages import private

STATE_DIR_NAME = ".scholar-fetch"
MANIFEST_NAME = "manifest.json"
JOURNAL_NAME = "publish-journal.json"
PARTIAL_NAME = "partial"

_PACKAGE_TEMP_RE = re.compile(
    r"(?:tmp[a-z0-9_]{8}|\.[0-9a-f]{64}\.[a-z0-9_]{8}\.tmp)\Z"
)
_LOCK_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_TERMINAL_JOURNAL_STATES = {"complete", "manifest", "committed"}
_FILE_FLAGS = (
    os.O_RDONLY
    | os.O_NOFOLLOW
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _empty_stats() -> dict[str, int]:
    return {"bytes": 0, "files": 0, "symlinks": 0, "special": 0}


def _check_no_symlink_components(path: Path) -> None:
    """Reject symlinks in both the supplied and normalized path spelling."""

    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise ValueError(f"路径组件不是目录 {candidate}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"拒绝符号链接路径 {candidate}")


def _absolute(value: str | os.PathLike[str]) -> Path:
    if isinstance(value, bool):
        raise ValueError("路径必须是字符串或 Path")
    try:
        raw = Path(value).expanduser()
    except (TypeError, OSError, RuntimeError, ValueError) as exc:
        raise ValueError("路径无效") from exc
    if not raw.is_absolute():
        raw = Path.cwd() / raw

    # Check before abspath normalizes ``link/..`` and after it normalizes the
    # path used by subsequent filesystem calls.
    _check_no_symlink_components(raw)
    normalized = Path(os.path.abspath(os.fspath(raw)))
    _check_no_symlink_components(normalized)
    return normalized


def _optional_lstat(path: Path) -> os.stat_result | None:
    path = _absolute(path)
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except NotADirectoryError as exc:
        raise ValueError(f"路径组件不是目录 {path}") from exc


def _directory(path: Path, *, require_private: bool = False) -> os.stat_result | None:
    path = _absolute(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except NotADirectoryError as exc:
        raise ValueError(f"路径组件不是目录 {path}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"路径不是目录 {path}")
    if require_private:
        private(path)
    return info


def _regular(path: Path) -> os.stat_result:
    path = _absolute(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    except NotADirectoryError as exc:
        raise ValueError(f"路径组件不是目录 {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"拒绝链接或特殊文件 {path}")
    return info


def _tree_stats(
    path: Path, *, exclude: Path | None = None, strict: bool = False
) -> dict[str, int]:
    """Count metadata without following symlinks or reading file contents."""

    path = _absolute(path)
    try:
        root_info = path.lstat()
    except FileNotFoundError:
        return _empty_stats()
    if not stat.S_ISDIR(root_info.st_mode):
        raise ValueError(f"路径不是目录 {path}")

    result = _empty_stats()
    excluded = _absolute(exclude) if exclude is not None else None

    def walk(directory: Path) -> None:
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise ValueError(f"无法扫描目录 {directory}: {exc}") from exc
        for entry in entries:
            child = Path(entry.path)
            if excluded is not None and child == excluded:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"无法检查路径 {child}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                if strict:
                    raise ValueError(f"拒绝删除含符号链接的目录 {directory}")
                result["symlinks"] += 1
            elif stat.S_ISDIR(info.st_mode):
                walk(child)
            elif stat.S_ISREG(info.st_mode):
                result["bytes"] += info.st_size
                result["files"] += 1
            else:
                if strict:
                    raise ValueError(f"拒绝删除含特殊文件的目录 {directory}")
                result["special"] += 1

    walk(path)
    return result


def _read_json(path: Path) -> Any:
    """Read a regular JSON file without following a final-component symlink."""

    path = _absolute(path)
    expected = _regular(path)
    try:
        fd = os.open(path, _FILE_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝链接或特殊文件 {path}") from exc
        raise ValueError(f"无法读取文件 {path}: {exc}") from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"拒绝链接或特殊文件 {path}")
        if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError(f"文件在读取前发生变化 {path}")
        blocks: list[bytes] = []
        while block := os.read(fd, 4 * 1024 * 1024):
            blocks.append(block)
        after = os.fstat(fd)
        if (
            opened.st_size != after.st_size
            or opened.st_mtime_ns != after.st_mtime_ns
            or opened.st_dev != after.st_dev
            or opened.st_ino != after.st_ino
        ):
            raise ValueError(f"文件在读取期间发生变化 {path}")
    finally:
        os.close(fd)
    try:
        return json.loads(b"".join(blocks).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError(f"文件不是有效 JSON {path}") from exc


def _cache_dir(config: Mapping[str, Any]) -> Path:
    if "cache_dir" not in config:
        raise ValueError("配置缺少 cache_dir")
    return _absolute(config["cache_dir"])


def _output_roots(config: Mapping[str, Any]) -> list[Path]:
    """Return configured output roots, defaulting to the current directory."""

    if "output_dirs" in config:
        value: Any = config["output_dirs"]
    elif "output_dir" in config:
        value = config["output_dir"]
    else:
        value = Path.cwd()

    if isinstance(value, Mapping):
        values: Sequence[Any] = [value]
    elif isinstance(value, (str, os.PathLike)):
        values = [value]
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        values = value
    else:
        raise ValueError("output_dirs 必须是路径或路径数组")

    roots: list[Path] = []
    seen: set[str] = set()
    for item in values:
        if isinstance(item, Mapping):
            item = item.get("path")
        if isinstance(item, bool) or not isinstance(item, (str, os.PathLike)):
            raise ValueError("output_dirs 包含无效路径")
        root = _absolute(item)
        key = os.fspath(root)
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def _task_directories(meta: Path) -> list[Path]:
    if _directory(meta, require_private=True) is None:
        return []
    tasks: list[Path] = []
    try:
        entries = sorted(os.scandir(meta), key=lambda entry: entry.name)
    except OSError as exc:
        raise ValueError(f"无法扫描元数据目录 {meta}: {exc}") from exc
    for entry in entries:
        path = _absolute(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise ValueError(f"无法检查路径 {path}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"拒绝符号链接路径 {path}")
        if stat.S_ISDIR(info.st_mode):
            private(path)
            tasks.append(path)
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"元数据目录含特殊文件 {path}")
    return tasks


def _has_journal(task: Path) -> bool:
    info = _optional_lstat(task / JOURNAL_NAME)
    if info is None:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"journal 不是普通文件 {task / JOURNAL_NAME}")
    return True


def _has_partial(task: Path) -> bool:
    info = _optional_lstat(task / PARTIAL_NAME)
    if info is None:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"partial 不是目录 {task / PARTIAL_NAME}")
    return True


def _manifest_summary(root: Path, task: Path, manifest: Path) -> dict[str, Any]:
    info = _regular(manifest)
    data = _read_json(manifest)
    if not isinstance(data, dict):
        raise ValueError(f"清单顶层必须是对象 {manifest}")
    files = data.get("files")
    if not isinstance(files, list):
        raise ValueError(f"清单 files 必须是数组 {manifest}")
    total_bytes = 0
    for item in files:
        if not isinstance(item, dict):
            raise ValueError(f"清单文件条目必须是对象 {manifest}")
        size = item.get("size")
        if type(size) is not int or size < 0:
            raise ValueError(f"清单文件大小无效 {manifest}")
        total_bytes += size

    source = data.get("source")
    if source is None and "repo" in data:
        source = "hf"
    elif source is None and "bucket" in data:
        source = "gcs"
    if source is not None and not isinstance(source, str):
        raise ValueError(f"清单 source 无效 {manifest}")

    return {
        "task": task.name,
        "root": str(root),
        "source": source,
        "revision": data.get("revision", data.get("commit")),
        "commit": data.get("commit"),
        "generation": data.get("generation"),
        "files": len(files),
        "file_count": len(files),
        "bytes": total_bytes,
        "total_bytes": total_bytes,
        "manifest": str(manifest),
        "manifest_path": str(manifest),
        "mtime": info.st_mtime,
        "mtime_ns": info.st_mtime_ns,
        "has_journal": _has_journal(task),
        "has_partial": _has_partial(task),
    }


def _public_stats(stats: Mapping[str, int]) -> dict[str, int]:
    return {
        "bytes": stats["bytes"],
        "files": stats["files"],
        "symlinks": stats["symlinks"],
        "special": stats["special"],
    }


def _current_lock_sha256() -> str:
    return runtime._load_lock().sha256


def cache_info(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return cache and output-metadata sizes without reading credentials."""

    cache = _cache_dir(config)
    hf_root = cache / "runtimes" / "hf"
    package_stats = _tree_stats(cache, exclude=hf_root)
    hf_stats = _tree_stats(hf_root)

    package_temporary = _empty_stats()
    if _directory(cache, require_private=True) is not None:
        try:
            entries = list(os.scandir(cache))
        except OSError as exc:
            raise ValueError(f"无法扫描 package cache {cache}: {exc}") from exc
        for entry in entries:
            if not _PACKAGE_TEMP_RE.fullmatch(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"无法检查路径 {entry.path}: {exc}") from exc
            if stat.S_ISREG(info.st_mode):
                package_temporary["bytes"] += info.st_size
                package_temporary["files"] += 1
            elif stat.S_ISLNK(info.st_mode):
                package_temporary["symlinks"] += 1
            else:
                package_temporary["special"] += 1

    current_hash = _current_lock_sha256()
    versions: list[dict[str, Any]] = []
    if _directory(hf_root) is not None:
        try:
            entries = sorted(os.scandir(hf_root), key=lambda entry: entry.name)
        except OSError as exc:
            raise ValueError(f"无法扫描 HF runtime {hf_root}: {exc}") from exc
        for entry in entries:
            if not _LOCK_HASH_RE.fullmatch(entry.name):
                continue
            path = _absolute(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"无法检查路径 {path}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"拒绝符号链接路径 {path}")
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"HF runtime 版本不是目录 {path}")
            versions.append(
                {
                    "lock_sha256": entry.name,
                    "path": str(path),
                    "current": entry.name == current_hash,
                    "exists": True,
                    **_public_stats(_tree_stats(path)),
                }
            )

    current_path = hf_root / current_hash
    current_info = _optional_lstat(current_path)
    current_stats = _tree_stats(current_path)
    current: dict[str, Any] = {
        "lock_sha256": current_hash,
        "path": str(current_path),
        "exists": current_info is not None,
        **_public_stats(current_stats),
    }

    outputs: list[dict[str, Any]] = []
    for root in _output_roots(config):
        meta = root / STATE_DIR_NAME
        outputs.append(
            {
                "path": str(root),
                "metadata_path": str(meta),
                "exists": _optional_lstat(meta) is not None,
                **_public_stats(_tree_stats(meta)),
            }
        )

    total_bytes = package_stats["bytes"] + hf_stats["bytes"]
    total_files = package_stats["files"] + hf_stats["files"]
    total_symlinks = package_stats["symlinks"] + hf_stats["symlinks"]
    for item in outputs:
        total_bytes += item["bytes"]
        total_files += item["files"]
        total_symlinks += item["symlinks"]

    return {
        "schema_version": 1,
        "package_cache": {
            "path": str(cache),
            **_public_stats(package_stats),
            "temporary": _public_stats(package_temporary),
        },
        "hf_runtime": {
            "path": str(hf_root),
            **_public_stats(hf_stats),
            "current": current,
            "versions": versions,
        },
        "outputs": outputs,
        "total_bytes": total_bytes,
        "total_files": total_files,
        "total_symlinks": total_symlinks,
    }


def _file_candidate(kind: str, path: Path, reason: str) -> dict[str, Any]:
    info = _regular(path)
    return {
        "kind": kind,
        "type": "file",
        "path": str(path),
        "reason": reason,
        "bytes": info.st_size,
        "files": 1,
        "mtime": info.st_mtime,
    }


def _directory_empty(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError as exc:
        raise ValueError(f"无法扫描目录 {path}: {exc}") from exc


def _directory_candidate(
    kind: str,
    path: Path,
    reason: str,
    *,
    empty_only: bool = False,
) -> dict[str, Any]:
    info = _directory(path, require_private=True)
    if info is None:
        raise ValueError(f"待删除目录不存在 {path}")
    stats = _tree_stats(path, strict=True)
    if empty_only and not _directory_empty(path):
        raise ValueError(f"目录非空，拒绝删除 {path}")
    return {
        "kind": kind,
        "type": "directory",
        "path": str(path),
        "reason": reason,
        "bytes": stats["bytes"],
        "files": stats["files"],
        "mtime": info.st_mtime,
        "empty_only": empty_only,
    }


def _validate_age(dry_run: bool, older_than_days: float | None) -> None:
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必须是布尔值")
    if older_than_days is None:
        return
    if (
        isinstance(older_than_days, bool)
        or not isinstance(older_than_days, (int, float))
        or not math.isfinite(older_than_days)
        or older_than_days < 0
    ):
        raise ValueError("older_than_days 必须是非负有限数")


def _cleanup_result(
    dry_run: bool,
    candidates: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    **extra: Any,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dry_run": dry_run,
        **extra,
        "candidates": candidates,
        "would_remove": candidates if dry_run else [],
        "removed": removed,
        "bytes": sum(item["bytes"] for item in candidates),
        "files": sum(item["files"] for item in candidates),
    }


def _remove_candidate(candidate: Mapping[str, Any]) -> None:
    path = _absolute(candidate["path"])
    if candidate["type"] == "file":
        _regular(path)
        path.unlink()
        return
    if candidate["type"] != "directory":
        raise ValueError(f"未知删除类型 {candidate['type']}")
    _directory(path, require_private=True)
    _tree_stats(path, strict=True)
    if candidate.get("empty_only") and not _directory_empty(path):
        raise ValueError(f"目录非空，拒绝删除 {path}")
    shutil.rmtree(path)


def _apply_candidates(
    candidates: list[dict[str, Any]], dry_run: bool
) -> list[dict[str, Any]]:
    if dry_run:
        return []
    removed: list[dict[str, Any]] = []
    for candidate in candidates:
        _remove_candidate(candidate)
        removed.append(candidate)
    return removed


def cache_prune(
    config: Mapping[str, Any],
    dry_run: bool = True,
    older_than_days: float | None = None,
) -> dict[str, Any]:
    """Plan or remove reconstructible cache data, never manifests or outputs."""

    _validate_age(dry_run, older_than_days)
    cache = _cache_dir(config)
    current_hash = _current_lock_sha256()
    candidates: list[dict[str, Any]] = []

    if _directory(cache, require_private=True) is not None:
        try:
            entries = sorted(os.scandir(cache), key=lambda entry: entry.name)
        except OSError as exc:
            raise ValueError(f"无法扫描 package cache {cache}: {exc}") from exc
        for entry in entries:
            if not _PACKAGE_TEMP_RE.fullmatch(entry.name):
                continue
            path = _absolute(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"无法检查路径 {path}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"拒绝符号链接路径 {path}")
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"package 临时路径不是普通文件 {path}")
            candidates.append(
                _file_candidate("package_temporary", path, "未完成的 package 临时下载")
            )

    hf_root = cache / "runtimes" / "hf"
    if _directory(hf_root) is not None:
        try:
            entries = sorted(os.scandir(hf_root), key=lambda entry: entry.name)
        except OSError as exc:
            raise ValueError(f"无法扫描 HF runtime {hf_root}: {exc}") from exc
        for entry in entries:
            if not _LOCK_HASH_RE.fullmatch(entry.name) or entry.name == current_hash:
                continue
            path = _absolute(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"无法检查路径 {path}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"拒绝符号链接路径 {path}")
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"HF runtime 版本不是目录 {path}")
            candidates.append(
                _directory_candidate("hf_runtime", path, "非当前锁文件的 HF runtime")
            )

    # A partial is safe to prune only when no journal claims the task.  A
    # manifest is the commit point and is never itself a deletion candidate.
    # Without an age policy partials are left alone.
    if older_than_days is not None:
        cutoff = time.time() - float(older_than_days) * 86400
        for root in _output_roots(config):
            meta = root / STATE_DIR_NAME
            for task in _task_directories(meta):
                if _optional_lstat(task / JOURNAL_NAME) is not None:
                    continue
                partial = task / PARTIAL_NAME
                partial_info = _optional_lstat(partial)
                if partial_info is None:
                    continue
                if not stat.S_ISDIR(partial_info.st_mode):
                    raise ValueError(f"partial 不是目录 {partial}")
                if partial_info.st_mtime > cutoff:
                    continue
                candidates.append(
                    _directory_candidate(
                        "partial", partial, "过期且无清单/journal 的未完成暂存"
                    )
                )

    # A publisher may have created a journal after the planning scan.
    if not dry_run:
        for candidate in candidates:
            if candidate["kind"] == "partial" and _has_journal(
                Path(candidate["path"]).parent
            ):
                raise ValueError("partial 在删除前出现 journal，拒绝删除")

    removed = _apply_candidates(candidates, dry_run)
    return _cleanup_result(
        dry_run,
        candidates,
        removed,
        older_than_days=older_than_days,
    )


def jobs_list(root: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """List completed manifests below one output directory."""

    output_root = _absolute(root)
    if _directory(output_root) is None:
        return []
    meta = output_root / STATE_DIR_NAME
    jobs: list[dict[str, Any]] = []
    for task in _task_directories(meta):
        manifest = task / MANIFEST_NAME
        if _optional_lstat(manifest) is not None:
            jobs.append(_manifest_summary(output_root, task, manifest))
    return jobs


def _terminal_journal(task: Path, root: Path, manifest_data: Mapping[str, Any]) -> bool:
    journal = task / JOURNAL_NAME
    if _optional_lstat(journal) is None:
        return False
    _regular(journal)
    data = _read_json(journal)
    if not isinstance(data, dict):
        raise ValueError(f"发布 journal 顶层必须是对象 {journal}")
    state = data.get("state")
    if state not in output._JOURNAL_STATES:
        raise ValueError(f"发布 journal state 无效 {journal}")
    if state not in _TERMINAL_JOURNAL_STATES:
        return False

    validated = output._load_journal(journal, state=task, dest=root)
    output._validate_journal_manifest(validated)
    if validated.get("manifest_data") != dict(manifest_data):
        raise ValueError(f"发布 journal 与当前清单不一致 {journal}")
    return True


def jobs_clean(root: str | os.PathLike[str], dry_run: bool = True) -> dict[str, Any]:
    """Remove empty completed partials and journals proven stale by a manifest."""

    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必须是布尔值")
    output_root = _absolute(root)
    candidates: list[dict[str, Any]] = []
    if _directory(output_root) is not None:
        meta = output_root / STATE_DIR_NAME
        for task in _task_directories(meta):
            manifest = task / MANIFEST_NAME
            if _optional_lstat(manifest) is None:
                continue

            # Verification includes the manifest schema and every published
            # file's size and SHA-256.  Nothing is deleted before it succeeds.
            manifest_data = output.verify(manifest)
            has_terminal_journal = _terminal_journal(task, output_root, manifest_data)
            if not has_terminal_journal and _has_journal(task):
                continue

            partial = task / PARTIAL_NAME
            if _optional_lstat(partial) is not None:
                _directory(partial, require_private=True)
                if _directory_empty(partial):
                    candidates.append(
                        _directory_candidate(
                            "partial",
                            partial,
                            "已完成任务的空 partial 目录",
                            empty_only=True,
                        )
                    )
            if has_terminal_journal:
                candidates.append(
                    _file_candidate(
                        "journal",
                        task / JOURNAL_NAME,
                        "已由当前清单证明过期的发布 journal",
                    )
                )

    # Fail closed if a journal changed state while candidates were collected.
    if not dry_run:
        checked: set[Path] = set()
        for candidate in candidates:
            task = Path(candidate["path"]).parent
            if task in checked or not _has_journal(task):
                continue
            manifest_data = output.verify(task / MANIFEST_NAME)
            if not _terminal_journal(task, output_root, manifest_data):
                raise ValueError("journal 在删除前变为活动状态或与清单不一致")
            checked.add(task)

    removed = _apply_candidates(candidates, dry_run)
    return _cleanup_result(dry_run, candidates, removed)


__all__ = ["cache_info", "cache_prune", "jobs_clean", "jobs_list"]
