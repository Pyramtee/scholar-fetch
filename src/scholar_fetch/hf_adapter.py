"""Runs inside the download sandbox. Only this file depends on huggingface_hub."""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from huggingface_hub import HfApi, __version__, hf_hub_url
from huggingface_hub.utils import filter_repo_objects, get_session

if __package__:
    from .adapters.base import (
        DEFAULT_CONNECTIONS,
        DEFAULT_MIN_SPLIT_SIZE,
        DEFAULT_RANGE_RETRIES,
    )
else:  # pragma: no cover - legacy direct /adapter.py execution
    DEFAULT_CONNECTIONS = 0
    DEFAULT_MIN_SPLIT_SIZE = 8 * 1024 * 1024
    DEFAULT_RANGE_RETRIES = 3

if TYPE_CHECKING:
    from .sandbox.progress import Progress
    from .sandbox.range_download import (
        RangeDownloadError,
        RangeUnsupported,
        build_range_plan,
        download_ranges,
    )
else:
    if __package__:
        from .sandbox.progress import Progress
        from .sandbox.range_download import (
            RangeDownloadError,
            RangeUnsupported,
            build_range_plan,
            download_ranges,
        )
    else:  # pragma: no cover - executed as /adapter.py in the sandbox
        _spec = importlib.util.spec_from_file_location(
            "_scholar_fetch_progress", Path(__file__).with_name("progress.py")
        )
        if _spec is None or _spec.loader is None:
            raise ImportError("无法加载沙箱进度模块")
        _progress = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_progress)
        Progress = _progress.Progress

        _range_spec = importlib.util.spec_from_file_location(
            "_scholar_fetch_range_download",
            Path(__file__).with_name("range_download.py"),
        )
        if _range_spec is None or _range_spec.loader is None:
            raise ImportError("无法加载沙箱 Range 下载模块")
        _range_download = importlib.util.module_from_spec(_range_spec)
        sys.modules[_range_spec.name] = _range_download
        _range_spec.loader.exec_module(_range_download)
        RangeDownloadError = _range_download.RangeDownloadError
        RangeUnsupported = _range_download.RangeUnsupported
        build_range_plan = _range_download.build_range_plan
        download_ranges = _range_download.download_ranges

CHUNK = 1024 * 1024


def git_file(common, commit, item, dst, progress=None):
    # Some gateways reply Content-Length: 0 to HEAD even on a nonempty Git blob.
    url = hf_hub_url(**common, filename=item.rfilename, revision=commit)
    target = dst / item.rfilename
    target.parent.mkdir(parents=True, exist_ok=True)
    blob = hashlib.sha1(f"blob {item.size}\0".encode(), usedforsecurity=False)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        try:
            with get_session().stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=int(os.environ["HF_HUB_DOWNLOAD_TIMEOUT"]),
            ) as response:
                response.raise_for_status()
                for block in response.iter_bytes(CHUNK):
                    if f.tell() + len(block) > item.size:
                        raise ValueError(f"响应超过清单大小 {item.rfilename}")
                    blob.update(block)
                    f.write(block)
                    if progress is not None:
                        progress.advance(len(block))
            if f.tell() != item.size or blob.hexdigest() != item.blob_id:
                raise ValueError(
                    f"Git 文件与仓库清单不符 {item.rfilename} ({f.tell()}/{item.size})"
                )
            f.flush()
            os.replace(f.name, target)
        finally:
            Path(f.name).unlink(missing_ok=True)
    return item.size


def lfs_partial_path(common, commit, item, dst):
    identity = json.dumps(
        [common, commit, item.rfilename], sort_keys=True, separators=(",", ":")
    ).encode()
    return (
        Path(dst)
        / ".cache"
        / "hf-lfs"
        / (hashlib.sha256(identity).hexdigest() + ".part")
    )


def range_control_path(common, commit, item, dst):
    identity = json.dumps(
        [common, commit, item.rfilename, item.size, item.lfs.sha256],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return (
        Path(dst)
        / ".cache"
        / "ranges"
        / (hashlib.sha256(identity).hexdigest() + ".json")
    )


def plan_lfs_ranges(item, job):
    return build_range_plan(
        item.size,
        connections=job.get("connections", DEFAULT_CONNECTIONS),
        min_split_size=job.get("min_split_size", DEFAULT_MIN_SPLIT_SIZE),
    )


def lfs_file(common, commit, item, dst, progress=None):
    url = hf_hub_url(**common, filename=item.rfilename, revision=commit)
    target = Path(dst) / item.rfilename
    target.parent.mkdir(parents=True, exist_ok=True)
    part = lfs_partial_path(common, commit, item, dst)
    part.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    offset = 0
    if part.exists():
        if part.stat().st_size > item.size:
            part.unlink()
        else:
            with part.open("rb") as existing:
                for block in iter(lambda: existing.read(CHUNK), b""):
                    digest.update(block)
                    offset += len(block)
            if offset == item.size:
                if digest.hexdigest() == item.lfs.sha256:
                    os.replace(part, target)
                    if progress is not None:
                        progress.resume(item.size)
                    return 0
                # A complete but corrupt partial cannot be resumed. Drop it
                # before requesting the full object so the progress total is
                # not reduced for bytes that will actually be downloaded.
                part.unlink()
                offset = 0
                digest = hashlib.sha256()
            elif progress is not None:
                progress.resume(offset)
    headers = {
        "Accept": "application/octet-stream",
        "Accept-Encoding": "identity",
    }
    if offset:
        headers["Range"] = f"bytes={offset}-"
    downloaded = 0
    with part.open("ab" if offset else "wb") as f:
        with get_session().stream(
            "GET",
            url,
            follow_redirects=True,
            headers=headers,
            timeout=int(os.environ["HF_HUB_DOWNLOAD_TIMEOUT"]),
        ) as response:
            response.raise_for_status()
            status = response.status_code
            if offset and status == 200:
                # The server ignored Range. Restart and restore the progress
                # total that was reduced for the discarded prefix.
                resumed = offset
                offset = 0
                digest = hashlib.sha256()
                f.seek(0)
                f.truncate()
                if progress is not None:
                    progress.add_total(resumed)
            elif offset:
                if status != 206 or response.headers.get("Content-Range") != (
                    f"bytes {offset}-{item.size - 1}/{item.size}"
                ):
                    part.unlink(missing_ok=True)
                    raise ValueError("LFS 续传 Content-Range 与清单不符")
            elif status != 200:
                part.unlink(missing_ok=True)
                raise ValueError("LFS 初始响应状态不符")
            for block in response.iter_bytes(CHUNK):
                if f.tell() + len(block) > item.size:
                    part.unlink(missing_ok=True)
                    raise ValueError(f"响应超过清单大小 {item.rfilename}")
                digest.update(block)
                f.write(block)
                downloaded += len(block)
                if progress is not None:
                    progress.advance(len(block))
        if f.tell() != item.size or digest.hexdigest() != item.lfs.sha256:
            part.unlink(missing_ok=True)
            raise ValueError(
                f"LFS 文件与仓库清单不符 {item.rfilename} ({f.tell()}/{item.size})"
            )
        f.flush()
    os.replace(part, target)
    return downloaded


def verify_lfs_target(target, item):
    if not reusable_file(target, item):
        target.unlink(missing_ok=True)
        raise ValueError(f"LFS 文件与仓库清单不符 {item.rfilename}")
    return True


def lfs_range_file(
    common, commit, item, dst, plan, range_retries=DEFAULT_RANGE_RETRIES, progress=None
):
    url = hf_hub_url(**common, filename=item.rfilename, revision=commit)
    target = Path(dst) / item.rfilename
    target.parent.mkdir(parents=True, exist_ok=True)

    def fetch_chunks(start, end):
        expected = end - start + 1
        headers = {
            "Accept": "application/octet-stream",
            "Accept-Encoding": "identity",
            "Range": f"bytes={start}-{end}",
        }
        received = 0
        with get_session().stream(
            "GET",
            url,
            follow_redirects=True,
            headers=headers,
            timeout=int(os.environ["HF_HUB_DOWNLOAD_TIMEOUT"]),
        ) as response:
            if response.status_code != 206:
                raise RangeUnsupported(f"LFS Range 响应状态不符 {response.status_code}")
            response.raise_for_status()
            if response.headers.get("Content-Range") != (
                f"bytes {start}-{end}/{item.size}"
            ):
                raise RangeDownloadError("LFS Range Content-Range 与清单不符")
            for block in response.iter_bytes(CHUNK):
                received += len(block)
                if received > expected:
                    raise RangeDownloadError(
                        f"LFS Range 响应超过请求范围 {item.rfilename}"
                    )
                yield block
            if received != expected:
                raise EOFError(
                    f"LFS Range 传输中断 {item.rfilename} ({received}/{expected})"
                )

    result = download_ranges(
        plan,
        fetch_chunks,
        target,
        control_path=range_control_path(common, commit, item, dst),
        progress=progress,
        retries=range_retries,
        fallback=lambda current: lfs_file(common, commit, item, dst, current),
        chunk_size=CHUNK,
        verify=lambda assembled: verify_lfs_target(assembled, item),
    )
    return result


def reusable_file(target, item):
    """Return whether an existing file matches the pinned repository metadata."""
    if not target.is_file() or target.stat().st_size != item.size:
        return False
    if item.lfs:
        digest = hashlib.sha256()
        expected = item.lfs.sha256
    else:
        digest = hashlib.sha1(f"blob {item.size}\0".encode(), usedforsecurity=False)
        expected = item.blob_id
    with target.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest() == expected


def plan_repo(info, job):
    files = job["files"]
    if files:
        plan = [
            f
            for f in info.siblings
            if any(
                f.rfilename.startswith(n) if n.endswith("/") else f.rfilename == n
                for n in files
            )
        ]
        for n in files:
            if not any(
                f.rfilename.startswith(n) if n.endswith("/") else f.rfilename == n
                for f in plan
            ):
                sys.exit(f"指定的文件或目录不存在 {n}")
    else:
        plan = list(
            filter_repo_objects(
                info.siblings,
                allow_patterns=job["include"],
                ignore_patterns=job["exclude"],
                key=lambda f: f.rfilename,
            )
        )
    if not plan:
        sys.exit("没有匹配文件，检查仓库类型、revision 和 include/exclude")
    names = {p.rfilename for p in plan}
    if len(names) != len(plan) or any(p.size is None or p.size < 0 for p in plan):
        sys.exit("仓库清单存在重复文件或缺失大小")
    for name in names:
        if (
            not name
            or name.startswith("/")
            or any(x in ("", ".", "..") for x in name.split("/"))
            or name.split("/")[0] in (".cache", ".scholar-fetch")
            or not name.isprintable()
        ):
            sys.exit("仓库含不支持的文件路径")
    return plan


def validate_limits(job, plan):
    max_files = job.get("max_files")
    if max_files is not None and len(plan) > max_files:
        raise ValueError(f"文件数 {len(plan)} 超过 max_files={max_files}")
    max_bytes = job.get("max_bytes")
    if max_bytes is not None:
        total = sum(item.size for item in plan)
        if total > max_bytes:
            raise ValueError(f"总大小 {total} 字节超过 max_bytes={max_bytes}")


def fetch(job, dst=None):
    dst = Path("/out") if dst is None else Path(dst)
    common = {"repo_id": job["repo"], "repo_type": job["repo_type"]}
    info = HfApi(token=False).repo_info(
        **common, revision=job["revision"], files_metadata=True, timeout=30
    )
    commit = info.sha
    if not commit or not re.fullmatch("[a-f0-9]{40}", commit):
        sys.exit("HF 没有返回提交号")
    if (
        job["revision"]
        and re.fullmatch("[a-f0-9]{40}", job["revision"])
        and commit != job["revision"]
    ):
        sys.exit("HF 返回的提交号与请求不一致")
    plan = plan_repo(info, job)
    validate_limits(job, plan)
    range_plans = {
        item.rfilename: plan_lfs_ranges(item, job) for item in plan if item.lfs
    }
    if job["sha256"] and len(plan) != 1:
        sys.exit("--sha256 仅用于单个文件")
    range_result: dict[str, int] = {}
    if not job["dry_run"]:
        pending = [
            item for item in plan if not reusable_file(dst / item.rfilename, item)
        ]
        remaining = sum(item.size for item in pending)
        disk_required = sum(
            item.size
            * (2 if item.lfs and range_plans[item.rfilename]["range_count"] > 1 else 1)
            for item in pending
        )
        if disk_required > shutil.disk_usage(dst).free:
            sys.exit(f"暂存空间不足，预计需 {disk_required} 字节")

        progress = Progress(job, remaining)
        started = time.monotonic()

        def download(item):
            if item.lfs:
                ranges = range_plans[item.rfilename]
                if ranges["range_count"] > 1:
                    metrics = lfs_range_file(
                        common,
                        commit,
                        item,
                        dst,
                        ranges,
                        job.get("range_retries", DEFAULT_RANGE_RETRIES),
                        progress,
                    )
                    return metrics["download_bytes"], metrics
                return lfs_file(common, commit, item, dst, progress), None
            return git_file(common, commit, item, dst, progress), None

        try:
            with ThreadPoolExecutor(max_workers=job["workers"]) as pool:
                outcomes = list(pool.map(download, pending))
        finally:
            progress.close()
        download_bytes = sum(outcome[0] for outcome in outcomes)
        range_metrics = [metrics for _, metrics in outcomes if metrics is not None]
        if range_metrics:
            range_result = {
                "range_count": sum(metrics["range_count"] for metrics in range_metrics),
                "connections_used": max(
                    metrics["connections_used"] for metrics in range_metrics
                ),
                "resumed_bytes": sum(
                    metrics["resumed_bytes"] for metrics in range_metrics
                ),
                "retries": sum(metrics["retries"] for metrics in range_metrics),
            }
        transfer_seconds = (
            round(time.monotonic() - started, 6) if download_bytes else 0.0
        )
    else:
        download_bytes = 0
        transfer_seconds = 0.0
    result: dict[str, Any] = {
        "commit": commit,
        "hub_version": __version__,
        "files": [
            {
                "path": item.rfilename,
                "size": item.size,
                **(
                    {"lfs_sha256": item.lfs.sha256}
                    if item.lfs
                    else {"git_blob": item.blob_id}
                ),
            }
            for item in sorted(plan, key=lambda x: x.rfilename)
        ],
    }
    if not job["dry_run"]:
        result.update(
            download_bytes=download_bytes,
            transfer_seconds=transfer_seconds,
            **range_result,
        )
    else:
        planned = [
            {"path": item.rfilename, **range_plans[item.rfilename]}
            for item in sorted(plan, key=lambda value: value.rfilename)
            if item.lfs and range_plans[item.rfilename]["range_count"] > 1
        ]
        if planned:
            result["range_plans"] = planned
    return result


def main():
    if not Path("/request.json").is_file() or not Path("/tmp/limited.crt").exists():
        sys.exit("Run via scholar-fetch hf download")
    try:
        result = fetch(json.loads(Path("/request.json").read_text())["job"])
        print("RESULT", json.dumps(result), flush=True)
    except Exception as exc:  # noqa: BLE001 - isolate SDK diagnostics at the process boundary
        # Preserve the exception chain for debugging without echoing signed URLs.
        current: BaseException | None = exc
        while current:
            response = getattr(current, "response", None)
            code = response.status_code if response is not None else ""
            msg = re.sub(
                r"https?://([\w.-]+)\S*", r"https://\1/…", str(current).split("\n")[0]
            )
            print(type(current).__name__, code, msg[:400], file=sys.stderr)
            current = current.__cause__
        sys.exit(1)


if __name__ == "__main__":
    main()
