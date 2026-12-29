"""Publish verified downloads without following replaced destination directories."""

import base64
import binascii
import copy
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any

from .errors import ChecksumMismatch, OutputConflict
from .packages import private, sha256


SCHEMA_VERSION = 1
JOURNAL_SCHEMA_VERSION = 1
_JOURNAL_NAME = "publish-journal.json"
_JOURNAL_STATES = {
    "downloading",
    "prepared",
    "linking",
    "linked",
    "complete",
    "manifest",
    "committed",
}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = (
    os.O_RDONLY
    | os.O_NOFOLLOW
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GIT_BLOB = re.compile(r"[0-9a-f]{40}\Z")
_GENERATION = re.compile(r"[1-9][0-9]{0,19}\Z")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]\Z")
_REPO = re.compile(r"[\w.-]+(?:/[\w.-]+)?\Z")


def _app_version():
    # Imported lazily so importing output does not create a package import cycle.
    from scholar_fetch import __version__

    return __version__


def filename(value):
    if (
        not value
        or not value.isprintable()
        or any(x in ("", ".", "..") for x in value.split("/"))
        or value.split("/")[0] in (".scholar-fetch", ".cache")
    ):
        raise ValueError(f"不支持的文件路径 {value!r}")
    return value


def regular(path, single=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (single and info.st_nlink != 1):
        raise ValueError(f"拒绝链接或特殊文件 {path}")
    return info


def check_tree(stage):
    for p in stage.rglob("*"):
        if not stat.S_ISDIR(p.lstat().st_mode):
            regular(p, True)


def destination(root, name):
    path = root / filename(name)
    for parent in reversed(path.parents):
        if parent == root or root not in parent.parents:
            continue
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError(f"目标目录不安全 {parent}")
    if path.is_symlink():
        raise ValueError(f"目标为符号链接 {path}")
    return path


def validate_job(job):
    from .adapters.base import (
        DEFAULT_CONNECTIONS,
        DEFAULT_MIN_SPLIT_SIZE,
        DEFAULT_RANGE_RETRIES,
        MAX_CONNECTIONS,
        MAX_RANGE_RETRIES,
    )

    if job["sha256"] is not None and not re.fullmatch("[0-9a-f]{64}", job["sha256"]):
        raise ValueError("请提供 64 位十六进制 SHA-256")
    if job["workers"] < 1:
        raise ValueError("--max-workers 需为正数")
    connections = job.get("connections", DEFAULT_CONNECTIONS)
    if (
        isinstance(connections, bool)
        or not isinstance(connections, int)
        or not 0 <= connections <= MAX_CONNECTIONS
    ):
        raise ValueError("--connections 需为 auto 或 0..16 的整数")
    min_split_size = job.get("min_split_size", DEFAULT_MIN_SPLIT_SIZE)
    if (
        isinstance(min_split_size, bool)
        or not isinstance(min_split_size, int)
        or min_split_size < 1
    ):
        raise ValueError("--min-split-size 需为正整数")
    range_retry_count = job.get("range_retries", DEFAULT_RANGE_RETRIES)
    if (
        isinstance(range_retry_count, bool)
        or not isinstance(range_retry_count, int)
        or not 0 <= range_retry_count <= MAX_RANGE_RETRIES
    ):
        raise ValueError("--range-retries 需为 0..10 的整数")
    if "atomic" in job and not isinstance(job["atomic"], bool):
        raise ValueError("atomic 需为布尔值")
    for key in ("max_files", "max_bytes"):
        value = job.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 1
        ):
            raise ValueError(f"--{key.replace('_', '-')} 需为正整数")
    source = job.get("source")
    if source not in (None, "hf", "gcs"):
        if not isinstance(source, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", source):
            raise ValueError("无效的下载来源")
        return
    if source == "gcs":
        from .gcs_adapter import validate_options

        validate_options(job)
        return
    if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", job["repo"]) or any(
        x in (".", "..") for x in job["repo"].split("/")
    ):
        raise ValueError("请提供 HF 仓库 ID，例如 ylecun/mnist")
    if job["files"] and (job["include"] or job["exclude"]):
        raise ValueError("指定文件和 --include/--exclude 请分开用")
    for name in job["files"]:
        filename(name.removesuffix("/"))


def _directory_info(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"输出路径含符号链接 {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"输出路径不是目录 {path}")
    return info


def preflight_destination(dest):
    """Validate and create the public output directory without taking its lock."""
    raw = Path(dest).expanduser().absolute()

    # Check the unnormalized path first so a component such as ``link/..``
    # cannot hide a symlink from the policy check.
    for candidate in reversed((raw, *raw.parents)):
        _directory_info(candidate)
    path = Path(os.path.abspath(os.fspath(raw)))
    for candidate in reversed((path, *path.parents)):
        _directory_info(candidate)

    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = _directory_info(path)
    if info is None:
        raise ValueError(f"输出目录在预检期间消失 {path}")
    if info.st_uid != os.getuid():
        raise ValueError(f"输出目录不属于当前用户 {path}")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise ValueError(f"输出目录不可被组或其他用户写入 {path}")

    resolved = path.resolve(strict=True)
    if resolved != path:
        raise ValueError(f"输出路径含符号链接 {path}")
    resolved_info = _directory_info(resolved)
    if resolved_info is None or (resolved_info.st_dev, resolved_info.st_ino) != (
        info.st_dev,
        info.st_ino,
    ):
        raise ValueError(f"输出目录在预检期间发生变化 {path}")
    try:
        private(resolved / ".scholar-fetch", True)
    except FileExistsError as exc:
        raise ValueError(f"元数据目录不安全 {resolved / '.scholar-fetch'}") from exc
    return resolved


def recover_stage(stage, dest):
    """Remove stage links left behind when publish crashed before unlink."""
    stage = Path(stage)
    dest = Path(dest)
    for src in stage.rglob("*"):
        info = src.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink <= 1:
            continue
        relative = src.relative_to(stage).as_posix()
        target = destination(dest, relative)
        try:
            target_info = regular(target)
        except FileNotFoundError:
            raise ValueError(f"暂存文件没有对应的已发布文件 {relative}") from None
        if (
            (info.st_dev, info.st_ino) != (target_info.st_dev, target_info.st_ino)
            or info.st_size != target_info.st_size
            or sha256(src) != sha256(target)
        ):
            raise ChecksumMismatch(f"暂存文件与已发布文件不一致 {relative}")
        src.unlink()


def _open_directory(path):
    """Open an absolute directory chain, rejecting symlinks in every component."""
    path = Path(os.path.abspath(os.fspath(path)))
    fd = os.open(path.anchor, _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"目标目录不安全 {path}") from exc
        raise
    except BaseException:
        os.close(fd)
        raise


def _fsync_fd(fd):
    os.fsync(fd)


def _open_parent(root_fd, parts, create=False):
    """Open a relative parent beneath an anchored root directory descriptor."""
    fd = os.dup(root_fd)
    try:
        for part in parts:
            created = False
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    os.close(fd)
                    return None
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    created = True
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"目标目录不安全 {part}") from exc
                raise
            if created:
                # Persist both the new directory and its entry in its parent
                # before a publication journal can claim it is durable.
                try:
                    _fsync_fd(child)
                    _fsync_fd(fd)
                except BaseException:
                    os.close(child)
                    raise
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _sha256_fd(fd):
    digest = hashlib.sha256()
    while block := os.read(fd, 4 * 1024 * 1024):
        digest.update(block)
    return digest.hexdigest()


def _open_file(parent_fd, name, single=False):
    """Return (stat, digest) for a regular file, or None when it is absent."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"拒绝链接或特殊文件 {name}") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (single and info.st_nlink != 1):
            raise ValueError(f"拒绝链接或特殊文件 {name}")
        digest = _sha256_fd(fd)
        after = os.fstat(fd)
        if info.st_size != after.st_size or info.st_mtime_ns != after.st_mtime_ns:
            raise ValueError(f"文件在校验期间发生变化 {name}")
        return info, digest
    finally:
        os.close(fd)


def _fsync_named_file(parent_fd, name):
    fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"拒绝链接或特殊文件 {name}")
        _fsync_fd(fd)
    finally:
        os.close(fd)


def _fsync_path(path):
    path = Path(path)
    fd = os.open(path, _FILE_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"拒绝链接或特殊文件 {path}")
        _fsync_fd(fd)
    finally:
        os.close(fd)


def _fsync_directory(path):
    fd = _open_directory(path)
    try:
        _fsync_fd(fd)
    finally:
        os.close(fd)


def _read_json_file(path):
    """Read a regular JSON file without following a final-component symlink."""
    path = Path(path)
    fd = os.open(path, _FILE_FLAGS)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"拒绝链接或特殊文件 {path}")
        blocks = []
        while block := os.read(fd, 4 * 1024 * 1024):
            blocks.append(block)
        after = os.fstat(fd)
        if info.st_size != after.st_size or info.st_mtime_ns != after.st_mtime_ns:
            raise ValueError(f"文件在读取期间发生变化 {path}")
    finally:
        os.close(fd)
    try:
        return json.loads(b"".join(blocks).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError(f"文件不是有效 JSON {path}") from exc


def _write_json_file(path, data, temporary=None):
    """Durably replace a JSON file and fsync its containing directory."""
    path = Path(path)
    tmp = (
        Path(temporary) if temporary is not None else path.with_name(path.name + ".tmp")
    )
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.unlink(missing_ok=True)
        tmp.write_text(payload, encoding="utf-8")
        _fsync_path(tmp)
        os.replace(tmp, path)
        _fsync_directory(path.parent)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _same_contents(size, digest, expected_size, expected_digest):
    return size == expected_size and digest == expected_digest


def _manifest_int(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"清单字段 {name} 必须是大于等于 {minimum} 的整数")
    return value


def _manifest_text(value, name, optional=False):
    if optional and value is None:
        return value
    if not isinstance(value, str) or not value:
        raise ValueError(f"清单字段 {name} 必须是字符串")
    return value


def _manifest_string_list(value, name, optional=True):
    if optional and value is None:
        return value
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"清单字段 {name} 必须是字符串数组")
    return value


def _manifest_object(value, name, recursive=False):
    if (
        not isinstance(value, str)
        or (not value and not recursive)
        or not value.isprintable()
    ):
        raise ValueError(f"清单字段 {name} 无效")
    return value


def _manifest_gcs_object(value, name, recursive=False):
    _manifest_object(value, name, recursive=recursive)
    if "\\" in value or (recursive and value and not value.endswith("/")):
        raise ValueError(f"清单字段 {name} 无效")
    if not recursive and value.endswith("/"):
        raise ValueError(f"清单字段 {name} 无效")
    relative = value[:-1] if recursive and value.endswith("/") else value
    if value and not relative:
        raise ValueError(f"清单字段 {name} 无效")
    if relative:
        filename(relative)
    return value


def _validate_manifest_data(data):
    if not isinstance(data, dict):
        raise ValueError("清单顶层必须是对象")
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != SCHEMA_VERSION
    ):
        raise ValueError(f"清单 schema_version 必须为 {SCHEMA_VERSION}")
    _manifest_text(data.get("app_version"), "app_version")

    files = data.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("清单文件列表为空或类型错误")

    if "workers" in data:
        _manifest_int(data["workers"], "workers", 1)
    if "dry_run" in data and not isinstance(data["dry_run"], bool):
        raise ValueError("清单字段 dry_run 必须是布尔值")
    if "sha256" in data and data["sha256"] is not None:
        if not isinstance(data["sha256"], str) or not _SHA256.fullmatch(data["sha256"]):
            raise ValueError("清单字段 sha256 必须是 64 位十六进制字符串")
    for name in ("include", "exclude"):
        if name in data:
            _manifest_string_list(data[name], name)
    if "revision" in data:
        _manifest_text(data["revision"], "revision", optional=True)
    if "repo" in data:
        repo = _manifest_text(data["repo"], "repo")
        if not _REPO.fullmatch(repo) or any(x in (".", "..") for x in repo.split("/")):
            raise ValueError("清单字段 repo 无效")
    if "repo_type" in data and data["repo_type"] not in ("model", "dataset", "space"):
        raise ValueError("清单字段 repo_type 无效")
    if "commit" in data:
        commit = _manifest_text(data["commit"], "commit")
        if not _GIT_BLOB.fullmatch(commit):
            raise ValueError("清单字段 commit 无效")
    if "hub_version" in data:
        _manifest_text(data["hub_version"], "hub_version")
    if "bucket" in data:
        bucket = _manifest_text(data["bucket"], "bucket")
        if not _BUCKET.fullmatch(bucket) or ".." in bucket:
            raise ValueError("清单字段 bucket 无效")
    if "object" in data:
        _manifest_gcs_object(
            data["object"], "object", recursive=data.get("recursive") is True
        )
    if "recursive" in data and not isinstance(data["recursive"], bool):
        raise ValueError("清单字段 recursive 必须是布尔值")
    if "generation" in data and data["generation"] is not None:
        generation = data["generation"]
        if not isinstance(generation, str) or not _GENERATION.fullmatch(generation):
            raise ValueError("清单字段 generation 无效")
    if "download_bytes" in data:
        _manifest_int(data["download_bytes"], "download_bytes")
    if "transfer_seconds" in data:
        value = data["transfer_seconds"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or value < 0
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            raise ValueError("清单字段 transfer_seconds 必须是非负有限数")

    source: Any = data.get("source")
    if "source" in data and (
        not isinstance(source, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", source)
    ):
        raise ValueError("清单字段 source 无效")
    selection: Any = data.get("selection")
    if "selection" in data:
        if not isinstance(selection, dict):
            raise ValueError("清单字段 selection 必须是对象")
        if "source" in selection and selection["source"] != source:
            raise ValueError("清单 selection 与 source 不一致")
        for name in ("include", "exclude", "files"):
            if name in selection:
                _manifest_string_list(selection[name], f"selection.{name}")
        if "files" in selection and selection["files"] is not None:
            for name in selection["files"]:
                filename(name.removesuffix("/"))
        if "repo" in selection:
            repo = _manifest_text(selection["repo"], "selection.repo")
            if not _REPO.fullmatch(repo) or any(
                part in (".", "..") for part in repo.split("/")
            ):
                raise ValueError("清单 selection.repo 无效")
        if "repo_type" in selection and selection["repo_type"] not in (
            "model",
            "dataset",
            "space",
        ):
            raise ValueError("清单 selection.repo_type 无效")
        if "revision" in selection:
            _manifest_text(selection["revision"], "selection.revision", optional=True)
        if "bucket" in selection:
            bucket = _manifest_text(selection["bucket"], "selection.bucket")
            if not _BUCKET.fullmatch(bucket) or ".." in bucket:
                raise ValueError("清单 selection.bucket 无效")
        if "object" in selection:
            _manifest_gcs_object(
                selection["object"],
                "selection.object",
                recursive=selection.get("recursive") is True,
            )
        if "recursive" in selection and not isinstance(selection["recursive"], bool):
            raise ValueError("清单 selection.recursive 必须是布尔值")
        if "generation" in selection and selection["generation"] is not None:
            value = selection["generation"]
            if not isinstance(value, str) or not _GENERATION.fullmatch(value):
                raise ValueError("清单 selection.generation 无效")

    required: tuple[str, ...]
    if source == "hf":
        required = (
            "workers",
            "dry_run",
            "sha256",
            "repo",
            "repo_type",
            "revision",
            "include",
            "exclude",
            "commit",
            "hub_version",
            "selection",
        )
    elif source == "gcs":
        required = (
            "workers",
            "dry_run",
            "sha256",
            "bucket",
            "object",
            "recursive",
            "generation",
            "include",
            "exclude",
            "download_bytes",
            "transfer_seconds",
            "selection",
        )
    else:
        required = (
            ("workers", "dry_run", "sha256", "selection") if source is not None else ()
        )
    if any(name not in data for name in required):
        raise ValueError("清单缺少任务字段")

    selection_required: tuple[str, ...]
    comparable: tuple[str, ...]
    if source == "hf":
        selection_required = (
            "source",
            "repo",
            "repo_type",
            "files",
            "revision",
            "include",
            "exclude",
        )
        comparable = ("repo", "repo_type", "revision", "include", "exclude")
    elif source == "gcs":
        selection_required = (
            "source",
            "bucket",
            "object",
            "recursive",
            "generation",
            "include",
            "exclude",
        )
        comparable = (
            "bucket",
            "object",
            "recursive",
            "generation",
            "include",
            "exclude",
        )
    else:
        selection_required = ("source",) if source is not None else ()
        comparable = ("source",) if source is not None else ()
    if any(name not in selection for name in selection_required):
        raise ValueError("清单 selection 缺少任务字段")
    if any(selection[name] != data[name] for name in comparable):
        raise ValueError("清单 selection 与任务字段不一致")

    paths = []
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("清单文件条目必须是对象")
        path = item.get("path")
        if not isinstance(path, str):
            raise ValueError("清单文件 path 必须是字符串")
        filename(path)
        paths.append(path)
        _manifest_int(item.get("size"), f"{path}.size")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError(f"清单文件 SHA-256 无效 {path}")

        if "git_blob" in item:
            value = _manifest_text(item["git_blob"], f"{path}.git_blob")
            if not _GIT_BLOB.fullmatch(value):
                raise ValueError(f"清单文件 git_blob 无效 {path}")
        if "lfs_sha256" in item:
            value = _manifest_text(item["lfs_sha256"], f"{path}.lfs_sha256")
            if not _SHA256.fullmatch(value):
                raise ValueError(f"清单文件 lfs_sha256 无效 {path}")
        if source == "hf" and (("git_blob" in item) == ("lfs_sha256" in item)):
            raise ValueError(f"HF 清单文件必须只有一种摘要 {path}")

        if source == "gcs":
            for name in ("object", "generation", "crc32c"):
                if name not in item:
                    raise ValueError(f"GCS 清单文件缺少 {name} {path}")
            _manifest_gcs_object(item["object"], f"{path}.object")
            generation = item["generation"]
            if not isinstance(generation, str) or not _GENERATION.fullmatch(generation):
                raise ValueError(f"GCS 清单文件 generation 无效 {path}")
            crc = item["crc32c"]
            if not isinstance(crc, str):
                raise ValueError(f"GCS 清单文件 crc32c 无效 {path}")
            try:
                if len(base64.b64decode(crc, validate=True)) != 4:
                    raise ValueError
            except (binascii.Error, ValueError):
                raise ValueError(f"GCS 清单文件 crc32c 无效 {path}") from None
        else:
            if "generation" in item:
                value = item["generation"]
                if not isinstance(value, str) or not _GENERATION.fullmatch(value):
                    raise ValueError(f"清单文件 generation 无效 {path}")
            if "crc32c" in item:
                crc = item["crc32c"]
                if not isinstance(crc, str):
                    raise ValueError(f"清单文件 crc32c 无效 {path}")
                try:
                    if len(base64.b64decode(crc, validate=True)) != 4:
                        raise ValueError
                except (binascii.Error, ValueError):
                    raise ValueError(f"清单文件 crc32c 无效 {path}") from None

    ordered = sorted(paths)
    for left, right in zip(ordered, ordered[1:]):
        if left == right or right.startswith(left + "/"):
            raise ValueError("清单含重复路径或文件与目录冲突")
    external = data.get("sha256")
    if external is not None and (len(files) != 1 or files[0]["sha256"] != external):
        raise ValueError("清单独立 SHA-256 与文件列表不一致")
    return files


def _absolute(path):
    return Path(path).expanduser().absolute()


def _journal_file(state):
    return _absolute(state) / _JOURNAL_NAME


def _new_journal(state, dest, stage, manifest_data, atomic=False):
    return {
        "schema_version": JOURNAL_SCHEMA_VERSION,
        "state": "downloading",
        "state_dir": str(_absolute(state)),
        "dest": str(_absolute(dest)),
        "stage": str(_absolute(stage)),
        "atomic": bool(atomic),
        "files": [],
        "manifest_data": copy.deepcopy(manifest_data),
    }


def _write_journal(journal, data):
    journal = Path(journal)
    parent_fd = _open_directory(journal.parent)
    os.close(parent_fd)
    _write_json_file(journal, data, journal.with_name("publish-journal.tmp"))


def _load_journal(journal, state=None, dest=None):
    journal = Path(journal)
    data = _read_json_file(journal)
    if not isinstance(data, dict):
        raise ValueError("发布 journal 顶层必须是对象")
    if (
        type(data.get("schema_version")) is not int
        or data["schema_version"] != JOURNAL_SCHEMA_VERSION
    ):
        raise ValueError(f"发布 journal schema_version 必须为 {JOURNAL_SCHEMA_VERSION}")
    if data.get("state") not in _JOURNAL_STATES:
        raise ValueError("发布 journal state 无效")

    state_dir = data.get("state_dir", journal.parent)
    if not isinstance(state_dir, str) or not state_dir:
        raise ValueError("发布 journal state_dir 必须是字符串")
    state_dir = _absolute(state_dir)
    if state_dir != _absolute(journal.parent):
        raise ValueError("发布 journal 与所在 state 目录不一致")
    if state is not None and state_dir != _absolute(state):
        raise ValueError("发布 journal 与任务 state 目录不一致")
    recorded_dest = data.get("dest")
    if recorded_dest is not None:
        if not isinstance(recorded_dest, str) or not recorded_dest:
            raise ValueError("发布 journal dest 必须是字符串")
        if dest is not None and _absolute(recorded_dest) != _absolute(dest):
            raise ValueError("发布 journal 与目标目录不一致")
    stage = data.get("stage", state_dir / "partial")
    if not isinstance(stage, str) or not stage:
        raise ValueError("发布 journal stage 必须是字符串")
    if "atomic" in data and not isinstance(data["atomic"], bool):
        raise ValueError("发布 journal atomic 必须是布尔值")

    files = data.get("files")
    if not isinstance(files, list):
        raise ValueError("发布 journal files 必须是数组")
    paths = []
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("发布 journal 文件条目必须是对象")
        path = item.get("path")
        if not isinstance(path, str):
            raise ValueError("发布 journal 文件 path 必须是字符串")
        filename(path)
        paths.append(path)
        for name in ("size", "dev", "ino"):
            value = item.get(name)
            if type(value) is not int or value < 0:
                raise ValueError(f"发布 journal 文件 {name} 必须是非负整数")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError(f"发布 journal 文件 SHA-256 无效 {path}")
        for name in ("created", "existed"):
            if name in item and not isinstance(item[name], bool):
                raise ValueError(f"发布 journal 文件 {name} 必须是布尔值")
        for name in ("source_dev", "source_ino"):
            if name in item and (type(item[name]) is not int or item[name] < 0):
                raise ValueError(f"发布 journal 文件 {name} 必须是非负整数")
    ordered = sorted(paths)
    for left, right in zip(ordered, ordered[1:]):
        if left == right or right.startswith(left + "/"):
            raise ValueError("发布 journal 含重复路径或文件与目录冲突")
    if not isinstance(data.get("manifest_data"), dict):
        raise ValueError("发布 journal manifest_data 必须是对象")
    return data


def _journal_stage(data, state):
    return _absolute(data.get("stage", _absolute(state) / "partial"))


def _validate_journal_manifest(data):
    files = _validate_manifest_data(data["manifest_data"])
    expected = sorted(
        (item["path"], item["size"], item["sha256"]) for item in data["files"]
    )
    actual = sorted((item["path"], item["size"], item["sha256"]) for item in files)
    if actual != expected:
        raise ValueError("发布 journal 文件与 manifest_data 不一致")


def _remove_journal(journal):
    journal = Path(journal)
    journal.unlink(missing_ok=True)
    _fsync_directory(journal.parent)


def _unlink_stage_match(stage_fd, parts, target_info, digest):
    parent_fd = _open_parent(stage_fd, parts[:-1])
    if parent_fd is None:
        return False
    try:
        opened = _open_file(parent_fd, parts[-1])
        if opened is None:
            return False
        info, source_digest = opened
        if (
            (info.st_dev, info.st_ino) != (target_info.st_dev, target_info.st_ino)
            or info.st_size != target_info.st_size
            or source_digest != digest
        ):
            return False
        os.unlink(parts[-1], dir_fd=parent_fd)
        _fsync_fd(parent_fd)
        return True
    finally:
        os.close(parent_fd)


def recover_publication(state, dest):
    """Finish a journaled publication, preserving conflicts for inspection."""
    state = _absolute(state)
    dest = _absolute(dest)
    journal = _journal_file(state)
    try:
        state_fd = _open_directory(state)
    except FileNotFoundError:
        return False
    else:
        os.close(state_fd)
    try:
        regular(journal)
    except FileNotFoundError:
        return False
    data = _load_journal(journal, state=state, dest=dest)
    if not data["files"]:
        if data["state"] == "downloading":
            return False
        raise ValueError("发布 journal 状态完整但没有文件记录")

    # Validate everything before changing the destination. A conflict must
    # leave both the target tree and the journal untouched.
    _validate_journal_manifest(data)

    # Replacing the manifest is the commit point.  A crash can leave the
    # journal in ``manifest`` after that replacement, or in ``committed``
    # before journal cleanup.  When the durable manifest already matches, only
    # the journal needs removing; rewriting it would make recovery fail during
    # an unrelated later disk-full or I/O error.
    if data["state"] in ("manifest", "committed"):
        manifest = state / "manifest.json"
        try:
            current = _read_json_file(manifest)
        except FileNotFoundError:
            pass
        else:
            _validate_manifest_data(current)
            if current == data["manifest_data"]:
                _remove_journal(journal)
                return True
            if data["state"] == "committed":
                raise OutputConflict("发布 journal 与已写入清单不一致，保留现场")

    stage = _journal_stage(data, state)
    try:
        stage_fd = _open_directory(stage)
    except FileNotFoundError:
        stage_fd = None
    dest_fd = _open_directory(dest)
    try:
        checks = []
        for entry in data["files"]:
            parts = entry["path"].split("/")
            parent_fd = _open_parent(dest_fd, parts[:-1])
            target = None
            if parent_fd is not None:
                try:
                    target = _open_file(parent_fd, parts[-1])
                finally:
                    os.close(parent_fd)
            source = None
            cleanup = False
            if target is not None:
                info, digest = target
                if info.st_size != entry["size"] or digest != entry["sha256"]:
                    raise OutputConflict(f"发布恢复冲突，保留现场 {entry['path']}")
                inode_matches = (info.st_dev, info.st_ino) == (
                    entry["dev"],
                    entry["ino"],
                )
                source_inode_matches = "source_dev" in entry and (
                    info.st_dev,
                    info.st_ino,
                ) == (entry["source_dev"], entry["source_ino"])
                if not inode_matches and not source_inode_matches:
                    raise OutputConflict(f"发布恢复冲突，保留现场 {entry['path']}")
                if stage_fd is not None:
                    src_parent_fd = _open_parent(stage_fd, parts[:-1])
                    if src_parent_fd is not None:
                        try:
                            source = _open_file(src_parent_fd, parts[-1])
                        finally:
                            os.close(src_parent_fd)
                    if source is not None:
                        source_info, source_digest = source
                        cleanup = (
                            (source_info.st_dev, source_info.st_ino)
                            == (info.st_dev, info.st_ino)
                            and source_info.st_size == info.st_size
                            and source_digest == digest
                        )
                        if not cleanup:
                            source = None
            else:
                if stage_fd is None:
                    raise OutputConflict(
                        f"发布恢复缺少暂存文件，保留现场 {entry['path']}"
                    )
                src_parent_fd = _open_parent(stage_fd, parts[:-1])
                if src_parent_fd is None:
                    raise OutputConflict(
                        f"发布恢复缺少暂存文件，保留现场 {entry['path']}"
                    )
                try:
                    source = _open_file(src_parent_fd, parts[-1])
                finally:
                    os.close(src_parent_fd)
                if source is None:
                    raise OutputConflict(
                        f"发布恢复缺少暂存文件，保留现场 {entry['path']}"
                    )
                source_info, source_digest = source
                if (
                    source_info.st_size != entry["size"]
                    or source_digest != entry["sha256"]
                    or (
                        "source_dev" in entry
                        and (
                            source_info.st_dev != entry["source_dev"]
                            or source_info.st_ino != entry["source_ino"]
                        )
                    )
                    or (
                        "source_dev" not in entry
                        and not entry.get("existed", False)
                        and (
                            source_info.st_dev != entry["dev"]
                            or source_info.st_ino != entry["ino"]
                        )
                    )
                ):
                    raise OutputConflict(
                        f"发布恢复暂存文件冲突，保留现场 {entry['path']}"
                    )
            checks.append((entry, parts, target, source, cleanup))

        for entry, parts, target, source, cleanup in checks:
            if target is None:
                if source is None:
                    raise OutputConflict(
                        f"发布恢复缺少暂存文件，保留现场 {entry['path']}"
                    )
                src_parent_fd = _open_parent(stage_fd, parts[:-1])
                if src_parent_fd is None:
                    raise OutputConflict(
                        f"发布恢复缺少暂存文件，保留现场 {entry['path']}"
                    )
                dest_parent_fd = None
                try:
                    _fsync_named_file(src_parent_fd, parts[-1])
                    dest_parent_fd = _open_parent(dest_fd, parts[:-1], create=True)
                    try:
                        os.link(
                            parts[-1],
                            parts[-1],
                            src_dir_fd=src_parent_fd,
                            dst_dir_fd=dest_parent_fd,
                            follow_symlinks=False,
                        )
                    except FileExistsError:
                        opened = _open_file(dest_parent_fd, parts[-1])
                        if opened is None or (
                            (opened[0].st_dev, opened[0].st_ino)
                            != (source[0].st_dev, source[0].st_ino)
                            or opened[0].st_size != entry["size"]
                            or opened[1] != entry["sha256"]
                        ):
                            raise OutputConflict(
                                f"发布恢复链接冲突，保留现场 {entry['path']}"
                            ) from None
                    linked = os.stat(
                        parts[-1], dir_fd=dest_parent_fd, follow_symlinks=False
                    )
                    if (
                        not stat.S_ISREG(linked.st_mode)
                        or (linked.st_dev, linked.st_ino)
                        != (source[0].st_dev, source[0].st_ino)
                        or linked.st_size != entry["size"]
                    ):
                        raise OutputConflict(
                            f"发布恢复链接冲突，保留现场 {entry['path']}"
                        )
                    _fsync_named_file(dest_parent_fd, parts[-1])
                    _fsync_fd(dest_parent_fd)
                    entry.update(
                        dev=linked.st_dev,
                        ino=linked.st_ino,
                        source_dev=source[0].st_dev,
                        source_ino=source[0].st_ino,
                        created=True,
                        existed=False,
                    )
                    target = (linked, entry["sha256"])
                finally:
                    if dest_parent_fd is not None:
                        os.close(dest_parent_fd)
                    os.close(src_parent_fd)
            if target is not None and source is not None:
                if cleanup or (
                    (source[0].st_dev, source[0].st_ino)
                    == (target[0].st_dev, target[0].st_ino)
                ):
                    _unlink_stage_match(stage_fd, parts, target[0], entry["sha256"])
            if target is not None:
                target_info = target[0]
                if "source_dev" in entry and (
                    target_info.st_dev,
                    target_info.st_ino,
                ) == (entry["source_dev"], entry["source_ino"]):
                    entry.update(
                        dev=target_info.st_dev,
                        ino=target_info.st_ino,
                        created=True,
                        existed=False,
                    )
                elif (
                    source is not None
                    and not entry.get("created", False)
                    and not entry.get("existed", False)
                    and (source[0].st_dev, source[0].st_ino)
                    == (target_info.st_dev, target_info.st_ino)
                ):
                    entry.update(
                        created=True,
                        source_dev=source[0].st_dev,
                        source_ino=source[0].st_ino,
                    )

        data["state"] = "complete"
        _write_journal(journal, data)
        _write_json_file(
            state / "manifest.json", data["manifest_data"], state / "manifest.tmp"
        )
        _remove_journal(journal)
        return True
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        os.close(dest_fd)


def rollback_publication(journal, dest):
    """Remove only files that the journal proves this publication created."""
    journal = _absolute(journal)
    dest = _absolute(dest)
    try:
        parent_fd = _open_directory(journal.parent)
    except FileNotFoundError:
        return False
    else:
        os.close(parent_fd)
    try:
        regular(journal)
    except FileNotFoundError:
        return False
    data = _load_journal(journal, dest=dest)
    state = _absolute(data.get("state_dir", journal.parent))
    if not data["files"]:
        if data["state"] != "downloading":
            raise ValueError("发布 journal 状态完整但没有文件记录")
        _remove_journal(journal)
        return True

    _validate_journal_manifest(data)

    # Replacing the manifest is the commit point. If a later fsync failed, the
    # new manifest proves that deleting its files would be unsafe.
    if data["state"] in ("manifest", "committed"):
        manifest = state / "manifest.json"
        try:
            current = _read_json_file(manifest)
        except FileNotFoundError:
            pass
        else:
            _validate_manifest_data(current)
            if current == data["manifest_data"]:
                _remove_journal(journal)
                return True
            if data["state"] == "committed":
                raise OutputConflict("发布 journal 与已写入清单不一致，保留现场")

    stage = _journal_stage(data, state)
    try:
        stage_fd = _open_directory(stage)
    except FileNotFoundError:
        stage_fd = None
    dest_fd = _open_directory(dest)
    try:
        candidates = []
        for entry in data["files"]:
            parts = entry["path"].split("/")
            confirmed = entry.get("created", False)
            link_in_progress = (
                data["state"] == "linking" and data.get("current") == entry["path"]
            )
            if not confirmed and not link_in_progress:
                continue
            parent_fd = _open_parent(dest_fd, parts[:-1])
            target = None
            if parent_fd is not None:
                try:
                    target = _open_file(parent_fd, parts[-1])
                finally:
                    os.close(parent_fd)
            if (
                not confirmed
                and link_in_progress
                and target is not None
                and stage_fd is not None
            ):
                src_parent_fd = _open_parent(stage_fd, parts[:-1])
                source = None
                if src_parent_fd is not None:
                    try:
                        source = _open_file(src_parent_fd, parts[-1])
                    finally:
                        os.close(src_parent_fd)
                if source is not None:
                    source_info, source_digest = source
                    target_info, target_digest = target
                    source_dev = entry.get("source_dev", entry["dev"])
                    source_ino = entry.get("source_ino", entry["ino"])
                    confirmed = (
                        (target_info.st_dev, target_info.st_ino)
                        == (entry["dev"], entry["ino"])
                        and target_info.st_size == entry["size"]
                        and target_digest == entry["sha256"]
                        and (source_info.st_dev, source_info.st_ino)
                        == (source_dev, source_ino)
                        and source_info.st_size == entry["size"]
                        and source_digest == entry["sha256"]
                        and (source_info.st_dev, source_info.st_ino)
                        == (target_info.st_dev, target_info.st_ino)
                    )
            if not confirmed or target is None:
                continue
            info, digest = target
            if (
                info.st_size != entry["size"]
                or digest != entry["sha256"]
                or info.st_dev != entry["dev"]
                or info.st_ino != entry["ino"]
            ):
                raise OutputConflict(f"发布回滚冲突，保留现场 {entry['path']}")
            candidates.append((entry, parts, info))

        for entry, parts, expected in candidates:
            parent_fd = _open_parent(dest_fd, parts[:-1])
            if parent_fd is None:
                continue
            try:
                current = _open_file(parent_fd, parts[-1])
                if current is None:
                    continue
                info, digest = current
                if (
                    info.st_size != expected.st_size
                    or info.st_mtime_ns != expected.st_mtime_ns
                    or info.st_dev != expected.st_dev
                    or info.st_ino != expected.st_ino
                    or digest != entry["sha256"]
                ):
                    raise OutputConflict(f"发布回滚冲突，保留现场 {entry['path']}")
                os.unlink(parts[-1], dir_fd=parent_fd)
                _fsync_fd(parent_fd)
            finally:
                os.close(parent_fd)
        _remove_journal(journal)
        return True
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        os.close(dest_fd)


def verify(manifest):
    try:
        manifest = Path(manifest)
    except TypeError as exc:
        raise ValueError("清单路径无效") from exc
    if len(manifest.parents) < 3:
        raise ValueError("清单路径层级不正确")
    if (
        manifest.name != "manifest.json"
        or manifest.parent.parent.name != ".scholar-fetch"
    ):
        raise ValueError("清单必须位于输出目录的 .scholar-fetch/<任务>/manifest.json")

    try:
        regular(manifest)
        data = json.loads(manifest.read_text())
    except OSError as exc:
        raise ValueError(f"无法读取清单 {manifest}") from exc
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError("清单不是有效 JSON") from exc
    files = _validate_manifest_data(data)

    root = manifest.parents[2]
    for item in files:
        path = destination(root, item["path"])
        try:
            matches = (
                regular(path).st_size == item["size"] and sha256(path) == item["sha256"]
            )
        except OSError as exc:
            raise ChecksumMismatch(f"校验失败 {path}") from exc
        if not matches:
            raise ChecksumMismatch(f"校验失败 {path}")
    return data


def publish(stage, dest, result, expected, journal=None, atomic=False):
    check_tree(stage)
    if expected and len(result["files"]) != 1:
        raise ValueError("--sha256 仅用于单个文件")

    stage = Path(stage)
    dest = Path(dest)
    journal = Path(journal) if journal is not None else None
    stage_fd = _open_directory(stage)
    dest_fd = None
    journal_data = None
    try:
        dest_fd = _open_directory(dest)
        try:
            prepared = []
            for f in result["files"]:
                path = filename(f["path"])
                parts = path.split("/")
                src_parent_fd = _open_parent(stage_fd, parts[:-1])
                if src_parent_fd is None:
                    raise ValueError(f"暂存文件不存在 {path}")
                try:
                    opened = _open_file(src_parent_fd, parts[-1], single=True)
                    if opened is None:
                        raise ValueError(f"暂存文件不存在 {path}")
                    info, digest = opened
                finally:
                    os.close(src_parent_fd)

                size = info.st_size
                if f["size"] is not None and f["size"] != size:
                    raise ChecksumMismatch(f"文件大小不符 {parts[-1]}")
                if f.get("lfs_sha256") and digest != f["lfs_sha256"]:
                    raise ChecksumMismatch(f"文件与 HF LFS 摘要不符 {parts[-1]}")
                if expected and digest != expected:
                    raise ChecksumMismatch(
                        f"独立 SHA-256 不符 {parts[-1]}，实际为 {digest}"
                    )
                f.update(size=size, sha256=digest)
                prepared.append((parts, info, size, digest))

            existing_by_path = {}
            pending = []
            for index, (parts, info, size, digest) in enumerate(prepared):
                path = "/".join(parts)
                parent_fd = _open_parent(dest_fd, parts[:-1])
                if parent_fd is None:
                    pending.append((index, parts, info, size, digest))
                    continue
                try:
                    existing = _open_file(parent_fd, parts[-1])
                    if existing is None:
                        pending.append((index, parts, info, size, digest))
                    else:
                        existing_info, existing_digest = existing
                        if not _same_contents(
                            existing_info.st_size,
                            existing_digest,
                            size,
                            digest,
                        ):
                            raise OutputConflict(
                                f"同名文件内容不同，保留原文件 {dest / path}，"
                                "请更换 --local-dir"
                            )
                        existing_by_path[path] = existing_info
                finally:
                    os.close(parent_fd)

            # Direct publish/verify round trips use the same manifest schema as
            # transfer. The journal stores the fully hashed manifest before the
            # first destination link is attempted.
            result["schema_version"] = SCHEMA_VERSION
            result["app_version"] = _app_version()
            if journal is not None:
                entries = []
                for parts, info, size, digest in prepared:
                    path = "/".join(parts)
                    existing = existing_by_path.get(path)
                    target = existing if existing is not None else info
                    entries.append(
                        {
                            "path": path,
                            "size": size,
                            "sha256": digest,
                            "dev": target.st_dev,
                            "ino": target.st_ino,
                            "source_dev": info.st_dev,
                            "source_ino": info.st_ino,
                            "created": False,
                            "existed": existing is not None,
                        }
                    )
                journal_data = {
                    "schema_version": JOURNAL_SCHEMA_VERSION,
                    "state": "prepared",
                    "state_dir": str(_absolute(journal.parent)),
                    "dest": str(_absolute(dest)),
                    "stage": str(_absolute(stage)),
                    "atomic": bool(atomic),
                    "files": entries,
                    "manifest_data": copy.deepcopy(result),
                }
                _write_journal(journal, journal_data)

            for index, parts, info, size, digest in pending:
                path = "/".join(parts)
                src_parent_fd = _open_parent(stage_fd, parts[:-1])
                if src_parent_fd is None:
                    raise ValueError(f"暂存文件不存在 {path}")
                dest_parent_fd = None
                try:
                    _fsync_named_file(src_parent_fd, parts[-1])
                    dest_parent_fd = _open_parent(dest_fd, parts[:-1], create=True)
                    if journal_data is not None:
                        journal_data["state"] = "linking"
                        journal_data["current"] = path
                        journal_data["files"][index].update(
                            dev=info.st_dev,
                            ino=info.st_ino,
                            source_dev=info.st_dev,
                            source_ino=info.st_ino,
                            created=False,
                            existed=False,
                        )
                        _write_journal(journal, journal_data)
                    try:
                        os.link(
                            parts[-1],
                            parts[-1],
                            src_dir_fd=src_parent_fd,
                            dst_dir_fd=dest_parent_fd,
                            follow_symlinks=False,
                        )
                    except FileExistsError:
                        existing = _open_file(dest_parent_fd, parts[-1])
                        if existing is not None and _same_contents(
                            existing[0].st_size, existing[1], size, digest
                        ):
                            if journal_data is not None:
                                entry = journal_data["files"][index]
                                same_inode = (
                                    existing[0].st_dev,
                                    existing[0].st_ino,
                                ) == (info.st_dev, info.st_ino)
                                entry.update(
                                    dev=existing[0].st_dev,
                                    ino=existing[0].st_ino,
                                    created=same_inode,
                                    existed=not same_inode,
                                )
                                journal_data["state"] = "linked"
                                _write_journal(journal, journal_data)
                                if same_inode:
                                    _fsync_named_file(dest_parent_fd, parts[-1])
                                    _fsync_fd(dest_parent_fd)
                            if (
                                journal_data is not None
                                and journal_data["files"][index]["created"]
                            ):
                                os.unlink(parts[-1], dir_fd=src_parent_fd)
                                _fsync_fd(src_parent_fd)
                            continue
                        raise OutputConflict(
                            f"同名文件内容不同，保留原文件 {dest / path}，"
                            "请更换 --local-dir"
                        ) from None

                    linked = os.stat(
                        parts[-1], dir_fd=dest_parent_fd, follow_symlinks=False
                    )
                    if (
                        not stat.S_ISREG(linked.st_mode)
                        or (linked.st_dev, linked.st_ino) != (info.st_dev, info.st_ino)
                        or linked.st_size != size
                        or linked.st_mtime_ns != info.st_mtime_ns
                    ):
                        if (linked.st_dev, linked.st_ino) == (info.st_dev, info.st_ino):
                            os.unlink(parts[-1], dir_fd=dest_parent_fd)
                            _fsync_fd(dest_parent_fd)
                        raise ValueError(f"暂存文件在发布期间发生变化 {path}")
                    _fsync_named_file(dest_parent_fd, parts[-1])
                    _fsync_fd(dest_parent_fd)
                    if journal_data is not None:
                        journal_data["files"][index].update(
                            dev=linked.st_dev,
                            ino=linked.st_ino,
                            source_dev=info.st_dev,
                            source_ino=info.st_ino,
                            created=True,
                            existed=False,
                        )
                        journal_data["state"] = "linked"
                        _write_journal(journal, journal_data)
                    os.unlink(parts[-1], dir_fd=src_parent_fd)
                    _fsync_fd(src_parent_fd)
                finally:
                    if dest_parent_fd is not None:
                        os.close(dest_parent_fd)
                    os.close(src_parent_fd)

            if journal_data is not None:
                journal_data["state"] = "complete"
                journal_data.pop("current", None)
                journal_data["manifest_data"] = copy.deepcopy(result)
                _write_journal(journal, journal_data)
        except BaseException:
            if atomic and journal is not None and journal_data is not None:
                rollback_publication(journal, dest)
            raise
    finally:
        if dest_fd is not None:
            os.close(dest_fd)
        os.close(stage_fd)


def transfer(channel, job, output):
    validate_job(job)
    if job["dry_run"]:
        return {
            **job,
            **channel.download(job, private(channel.work / "preview", True)),
            "schema_version": SCHEMA_VERSION,
            "app_version": _app_version(),
        }
    dest = preflight_destination(output)
    meta = private(dest / ".scholar-fetch", True)
    _fsync_directory(dest)
    atomic = job.get("atomic", False)
    key = {
        k: v
        for k, v in job.items()
        if k
        not in (
            "workers",
            "connections",
            "min_split_size",
            "range_retries",
            "dry_run",
            "sha256",
            "atomic",
            "quiet",
            "verbose",
            "progress_tty",
        )
    }
    tag = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:20]
    state = private(meta / tag, True)
    _fsync_directory(meta)
    manifest = state / "manifest.json"
    journal = state / _JOURNAL_NAME
    stage = state / "partial"

    def initial_journal():
        skeleton = {
            **job,
            "selection": key,
            "schema_version": SCHEMA_VERSION,
            "app_version": _app_version(),
            "files": [],
        }
        _write_journal(
            journal, _new_journal(state, dest, stage, skeleton, atomic=atomic)
        )

    with (meta / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"已有下载任务正在使用 {dest}") from None
        channel.trace(f"暂存目录 {stage}")
        try:
            regular(journal)
        except FileNotFoundError:
            initial_journal()
        recover_publication(state, dest)

        pinned = job.get("generation") or re.fullmatch(
            "[a-f0-9]{40}", job.get("revision") or ""
        )
        if manifest.exists() and pinned:
            previous = verify(manifest)
            if job.get("source") == "gcs":
                version_matches = (
                    len(previous["files"]) == 1
                    and previous["files"][0].get("generation") == job["generation"]
                )
            elif job.get("revision"):
                version_matches = previous.get("commit") == job["revision"]
            elif job.get("generation"):
                version_matches = (
                    len(previous["files"]) == 1
                    and previous["files"][0].get("generation") == job["generation"]
                )
            else:
                version_matches = False
            if version_matches and previous.get("selection") == key:
                if job["sha256"] and (
                    len(previous["files"]) != 1
                    or previous["files"][0]["sha256"] != job["sha256"]
                ):
                    raise ChecksumMismatch("已有文件与独立 SHA-256 不符")
                if job.get("source") == "gcs":
                    previous.update(download_bytes=0, transfer_seconds=0)
                elif job.get("source") == "hf":
                    previous.update(download_bytes=0, transfer_seconds=0)
                try:
                    regular(journal)
                except FileNotFoundError:
                    pass
                else:
                    _remove_journal(journal)
                return {
                    **previous,
                    "sha256": job["sha256"],
                    "manifest": str(manifest),
                    "reused": True,
                }

        # Recovery may have committed and removed an older journal. Start a
        # fresh transaction before downloading whenever no reuse was possible.
        try:
            regular(journal)
        except FileNotFoundError:
            initial_journal()
        private(stage, True)
        _fsync_directory(state)
        recover_stage(stage, dest)
        check_tree(stage)
        result = channel.download(job, stage)
        data = {
            **job,
            **result,
            "selection": key,
            "schema_version": SCHEMA_VERSION,
            "app_version": _app_version(),
        }
        try:
            publish(stage, dest, data, job["sha256"], journal=journal, atomic=atomic)
            journal_data = _load_journal(journal, state=state, dest=dest)
            journal_data["state"] = "manifest"
            journal_data["manifest_data"] = copy.deepcopy(data)
            _write_journal(journal, journal_data)
            _write_json_file(manifest, data, state / "manifest.tmp")
            journal_data["state"] = "committed"
            _write_journal(journal, journal_data)
        except BaseException:
            if atomic:
                rollback_publication(journal, dest)
            raise
        shutil.rmtree(stage)
        _remove_journal(journal)
        return {**data, "manifest": str(manifest)}
