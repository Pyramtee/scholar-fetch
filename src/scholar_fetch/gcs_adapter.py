"""Anonymous Google Cloud Storage JSON API. The transport runs only in the download sandbox."""

import base64
import ctypes
import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlencode, urlsplit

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

FIELDS = "name,size,generation,crc32c"
CHUNK = 1024 * 1024
# Runtime defaults mirror adapters.base without importing the adapter registry,
# which would pull optional HF dependencies into the GCS-only sandbox.
DEFAULT_CONNECTIONS = 0
DEFAULT_MIN_SPLIT_SIZE = 8 * 1024 * 1024
DEFAULT_RANGE_RETRIES = 3


def safe_path(name):
    if (
        not name
        or not name.isprintable()
        or "\\" in name
        or any(part in ("", ".", "..") for part in name.split("/"))
        or name.split("/")[0] in (".scholar-fetch", ".cache")
    ):
        raise ValueError(f"不支持的 GCS 文件路径 {name!r}")
    return name


def parse_uri(uri, recursive=False):
    if not uri.isprintable() or "?" in uri or "#" in uri:
        raise ValueError("请使用无查询参数、无签名的公开 GCS 路径")
    parsed = urlsplit(uri)
    if parsed.scheme == "gs" and uri.startswith("gs://"):
        bucket, key = parsed.netloc, parsed.path.removeprefix("/")
    elif parsed.scheme == "https" and parsed.netloc == "storage.googleapis.com":
        bucket, _, key = parsed.path.removeprefix("/").partition("/")
        key = unquote(key, errors="strict")
    else:
        raise ValueError(
            "请使用 gs://bucket/object 或 https://storage.googleapis.com/bucket/object"
        )
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket)
        or ".." in bucket
    ):
        raise ValueError("GCS bucket 名称无效")
    if recursive:
        if key and not key.endswith("/"):
            raise ValueError("--recursive 需要以 / 结尾的目录前缀")
        if key:
            safe_path(key[:-1])
    else:
        if not key or key.endswith("/"):
            raise ValueError("请指定单个对象，下载整个目录请显式加 --recursive")
        safe_path(key)
    return bucket, key


def _positive_limit(job, name):
    value = job.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"--{name} 必须为正整数")
    return value


def _check_limits(count, total, max_files, max_bytes):
    if max_files is not None and count > max_files:
        raise ValueError(f"GCS 选中文件数 {count} 超过 max_files={max_files}")
    if max_bytes is not None and total > max_bytes:
        raise ValueError(f"GCS 选中文件总大小 {total} 超过 max_bytes={max_bytes}")


def validate_options(job):
    if job["recursive"]:
        if job["generation"] is not None:
            raise ValueError("--generation 只能用于单对象")
    elif job["include"] or job["exclude"]:
        raise ValueError("--include 和 --exclude 需搭配 --recursive")
    if job["generation"] is not None and not re.fullmatch(
        "[1-9][0-9]{0,19}", job["generation"]
    ):
        raise ValueError("generation 必须为正整数")
    _positive_limit(job, "max_files")
    _positive_limit(job, "max_bytes")


class Storage:
    def __init__(self, endpoint, timeout, context):
        self.endpoint = endpoint
        self.timeout = timeout
        self.context = context

    @contextmanager
    def get(self, path, params, offset=None, end=None):
        url = path + "?" + urlencode(params, quote_via=quote)
        conn = http.client.HTTPSConnection(
            self.endpoint, timeout=self.timeout, context=self.context
        )
        # Request the stored bytes of objects marked Content-Encoding: gzip.
        headers = {"Accept-Encoding": "identity" if offset is None else "gzip"}
        if offset is not None and (offset or end is not None):
            if end is not None and end < offset:
                raise ValueError("GCS Range 结束位置小于起始位置")
            headers["Range"] = (
                f"bytes={offset}-{end}" if end is not None else f"bytes={offset}-"
            )
        try:
            conn.request("GET", url, headers=headers)
            with conn.getresponse() as resp:
                if resp.status not in (200, 206):
                    hints = {
                        400: "检查路径与 Requester Pays 计费要求",
                        401: "不允许匿名访问",
                        403: "无匿名读取或列举权限，或需要计费项目",
                        404: "对象、版本或 bucket 不存在",
                        412: "对象版本已变化",
                        416: "断点与文件大小不符",
                        429: "请求受限，请稍后重试或降低并发",
                    }
                    raise RuntimeError(
                        f"GCS HTTP {resp.status}，"
                        + hints.get(resp.status, "请求失败，未跟随重定向")
                    )
                yield resp
        finally:
            conn.close()

    def metadata(self, path, params):
        with self.get(path, params) as resp:
            if resp.status != 200:
                raise ValueError("GCS 清单响应不完整")
            return json.load(resp)

    def plan(self, job):
        max_files = _positive_limit(job, "max_files")
        max_bytes = _positive_limit(job, "max_bytes")
        key = job["object"]
        root = f"/storage/v1/b/{job['bucket']}/o"
        if not job["recursive"]:
            params = {"fields": FIELDS}
            if job["generation"]:
                params["generation"] = job["generation"]
            item = self.metadata(root + "/" + quote(key, safe=""), params)
            if item["name"] != key or (
                job["generation"] and item["generation"] != job["generation"]
            ):
                raise ValueError("GCS 返回的对象或版本不符")
            selected = record(item, key.rsplit("/", 1)[-1])
            _check_limits(1, selected["size"], max_files, max_bytes)
            yield selected
            return
        params = {"fields": f"nextPageToken,items({FIELDS})", "prefix": key}
        expected = job.get("expected_files")
        expected_by_path = None
        if expected is not None:
            if not isinstance(expected, list) or not expected:
                raise ValueError("GCS plan expected_files 必须是非空数组")
            expected_by_path = {}
            for item in expected:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise ValueError("GCS plan expected_files 无效")
                if any(field not in item for field in ("size", "generation", "crc32c")):
                    raise ValueError("GCS plan expected_files 缺少版本固定信息")
                path = safe_path(item["path"])
                if path in expected_by_path:
                    raise ValueError("GCS plan expected_files 含重复路径")
                expected_by_path[path] = item
        seen = set()
        selected_paths = set()
        count = total = 0
        while True:
            page = self.metadata(root, params)
            for item in page.get("items", []):
                name = item["name"]
                if not name.startswith(key):
                    raise ValueError("GCS 返回的对象越出指定前缀")
                if name.endswith("/"):
                    if int(item["size"]) != 0:
                        raise ValueError("目录标记含非空数据，不能映射为本地文件")
                    continue
                relative = name[len(key) :]
                if job["include"] and not any(
                    fnmatchcase(relative, p) for p in job["include"]
                ):
                    continue
                if any(fnmatchcase(relative, p) for p in job["exclude"] or ()):
                    continue
                selected = record(item, relative)
                if selected["path"] in selected_paths:
                    raise ValueError("GCS 列表含重复文件")
                selected_paths.add(selected["path"])
                if expected_by_path is not None:
                    approved = expected_by_path.get(selected["path"])
                    if approved is None:
                        raise ValueError("GCS 对象清单与 plan 不一致")
                    for field in ("size", "generation", "crc32c"):
                        if field in approved and selected[field] != approved[field]:
                            raise ValueError("GCS 对象版本或元数据与 plan 不一致")
                count += 1
                total += selected["size"]
                _check_limits(count, total, max_files, max_bytes)
                yield selected
            token = page.get("nextPageToken")
            if not token:
                break
            if token in seen:
                raise ValueError("GCS 列表分页标记重复")
            seen.add(token)
            params["pageToken"] = token
        if expected_by_path is not None and selected_paths != set(expected_by_path):
            raise ValueError("GCS 对象清单与 plan 不一致")


def record(item, relative):
    size = int(item["size"])
    version = item["generation"]
    if (
        size < 0
        or not re.fullmatch("[1-9][0-9]{0,19}", version)
        or len(base64.b64decode(item["crc32c"], validate=True)) != 4
    ):
        raise ValueError("无效的 GCS 对象元数据")
    return {
        "object": item["name"],
        "path": safe_path(relative),
        "size": size,
        "generation": version,
        "crc32c": item["crc32c"],
    }


def _crc32c_python(crc, data, length):
    """Streaming reflected CRC32C, compatible with ext2fs_crc32c_le."""
    crc &= 0xFFFFFFFF
    view = memoryview(data).cast("B")
    if length < 0 or length > len(view):
        raise ValueError("CRC32C 数据长度无效")
    table = _CRC32C_TABLE
    for byte in view[:length]:
        crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc & 0xFFFFFFFF


def _crc32c_table():
    table = []
    for value in range(256):
        for _ in range(8):
            value = (value >> 1) ^ (0x82F63B78 if value & 1 else 0)
        table.append(value)
    return tuple(table)


_CRC32C_TABLE = _crc32c_table()


def crc32c_function():
    # Ubuntu's libext2fs exports a streaming CRC32C primitive. GCS stores it big-endian.
    fn: Any
    try:
        native = ctypes.CDLL("libext2fs.so.2").ext2fs_crc32c_le
    except (AttributeError, OSError):
        fn = _crc32c_python
    else:
        native.argtypes = (ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t)
        native.restype = ctypes.c_uint32
        fn = native
    if fn(0xFFFFFFFF, b"123456789", 9) ^ 0xFFFFFFFF != 0xE3069283:
        raise RuntimeError("CRC32C 自检未通过")
    return fn


def partial_path(cache, item):
    identity = json.dumps([item["object"], item["generation"]]).encode()
    return cache / (hashlib.sha256(identity).hexdigest() + ".part")


def range_control_path(cache, item):
    identity = json.dumps(
        [item["object"], item["generation"], item["size"], item["crc32c"]],
        separators=(",", ":"),
    ).encode()
    return cache / (hashlib.sha256(identity).hexdigest() + ".json")


def plan_object_ranges(item, job):
    return build_range_plan(
        item["size"],
        connections=job.get("connections", DEFAULT_CONNECTIONS),
        min_split_size=job.get("min_split_size", DEFAULT_MIN_SPLIT_SIZE),
    )


def verify_assembled(part, item, update):
    if not part.is_file() or part.stat().st_size != item["size"]:
        part.unlink(missing_ok=True)
        raise ValueError(f"GCS 组装文件大小不符 {item['path']}")
    crc = 0xFFFFFFFF
    with part.open("rb") as src:
        for block in iter(lambda: src.read(CHUNK), b""):
            crc = update(crc, block, len(block))
    checksum = base64.b64encode((crc ^ 0xFFFFFFFF).to_bytes(4, "big")).decode()
    if checksum != item["crc32c"]:
        part.unlink(missing_ok=True)
        raise ValueError(f"GCS CRC32C 不符 {item['path']}，已丢弃损坏的分片")


def fetch_range_chunks(api, bucket, item, start, end):
    size = item["size"]
    if start < 0 or end < start or end >= size:
        raise RangeDownloadError("GCS Range 边界与清单不符")
    path = f"/download/storage/v1/b/{bucket}/o/" + quote(item["object"], safe="")
    params: dict[str, Any] = {"alt": "media", "generation": item["generation"]}
    with api.get(path, params, start, end) as resp:
        if (
            resp.getheader("X-Goog-Generation", item["generation"])
            != item["generation"]
        ):
            raise ValueError("下载响应的 GCS generation 不符")
        if resp.status != 206:
            raise RangeUnsupported("GCS 不支持 Range 下载")
        expected = f"bytes {start}-{end}/{size}"
        if resp.getheader("Content-Range") != expected:
            raise RangeDownloadError("GCS Range Content-Range 与清单不符")
        remaining = end - start + 1
        while remaining:
            block = resp.read(min(CHUNK, remaining))
            if not block:
                raise EOFError(f"GCS Range 传输中断 {item['path']}，重试原命令可续传")
            if len(block) > remaining:
                raise RangeDownloadError("GCS Range 响应超过计划大小")
            remaining -= len(block)
            yield block


def download_one(api, bucket, item, part, update, progress=None):
    size = item["size"]
    offset = 0
    crc = 0xFFFFFFFF
    if part.exists() and part.stat().st_size <= size:
        with part.open("rb") as src:
            for block in iter(lambda: src.read(CHUNK), b""):
                crc = update(crc, block, len(block))
                offset += len(block)
        if progress is not None and offset:
            progress.resume(offset)
    if offset < size:
        path = f"/download/storage/v1/b/{bucket}/o/" + quote(item["object"], safe="")
        params: dict[str, Any] = {"alt": "media", "generation": item["generation"]}
        with api.get(path, params, offset) as resp:
            if (
                resp.getheader("X-Goog-Generation", item["generation"])
                != item["generation"]
            ):
                raise ValueError("下载响应的 GCS generation 不符")
            if resp.status == 206:
                if (
                    resp.getheader("Content-Range")
                    != f"bytes {offset}-{size - 1}/{size}"
                ):
                    raise ValueError("GCS 续传 Content-Range 与清单不符")
            else:
                # A server ignoring Range has sent the full representation.
                if progress is not None and offset:
                    progress.add_total(offset)
                offset, crc = 0, 0xFFFFFFFF
            n = offset
            with part.open("ab" if offset else "wb") as f:
                while block := resp.read(CHUNK):
                    n += len(block)
                    if n > size:
                        raise ValueError(f"GCS 响应超过清单大小 {item['path']}")
                    crc = update(crc, block, len(block))
                    f.write(block)
                    if progress is not None:
                        progress.advance(len(block))
            if n != size:
                raise ValueError(
                    f"GCS 传输中断 {item['path']} ({n}/{size})，重试原命令可续传"
                )
    elif not size:
        part.write_bytes(b"")
    checksum = base64.b64encode((crc ^ 0xFFFFFFFF).to_bytes(4, "big")).decode()
    if checksum != item["crc32c"]:
        part.unlink(missing_ok=True)
        raise ValueError(f"GCS CRC32C 不符 {item['path']}，已丢弃损坏的分片")
    return size - offset


def fetch(job, api, dest):
    files = list(api.plan(job))
    if not files:
        raise ValueError("GCS 没有匹配的文件，请检查前缀和筛选条件")
    paths = {i["path"] for i in files}
    if len(files) != len(paths) or any(
        str(p) in paths for name in paths for p in Path(name).parents
    ):
        raise ValueError("GCS 清单含重名或文件与目录冲突")
    if job["sha256"] and len(files) != 1:
        raise ValueError("--sha256 仅用于单个文件")
    plans = [plan_object_ranges(item, job) for item in files]
    result: dict[str, Any] = {"files": files}
    if job["dry_run"]:
        range_plans = [
            {
                "path": item["path"],
                "size": item["size"],
                "connections": plan["connections"],
                "range_count": plan["range_count"],
                "ranges": plan["ranges"],
            }
            for item, plan in zip(files, plans)
            if plan["range_count"] > 1
        ]
        if range_plans:
            result["range_plans"] = range_plans
        return result
    update = crc32c_function()
    cache = dest / ".cache" / "gcs"
    range_cache = dest / ".cache" / "ranges"
    cache.mkdir(parents=True, exist_ok=True)
    parts = [partial_path(cache, i) for i in files]
    needed = sum(
        2 * i["size"]
        if plan["range_count"] > 1
        else max(0, i["size"] - (p.stat().st_size if p.exists() else 0))
        for i, p, plan in zip(files, parts, plans)
    )
    if needed > shutil.disk_usage(dest).free:
        raise RuntimeError(f"暂存空间不足，预计还需 {needed} 字节")
    progress = Progress(job, sum(item["size"] for item in files))
    started = time.monotonic()

    def download_item(item, part, plan):
        if plan["range_count"] <= 1:
            return download_one(api, job["bucket"], item, part, update, progress), None

        def fallback(current_progress):
            return download_one(
                api, job["bucket"], item, part, update, current_progress
            )

        metrics = download_ranges(
            plan,
            lambda start, end: fetch_range_chunks(api, job["bucket"], item, start, end),
            part,
            range_control_path(range_cache, item),
            progress=progress,
            retries=job.get("range_retries", DEFAULT_RANGE_RETRIES),
            fallback=fallback,
            verify=lambda assembled: verify_assembled(assembled, item, update),
        )
        return metrics["download_bytes"], metrics

    try:
        with ThreadPoolExecutor(max_workers=job["workers"]) as pool:
            outcomes = list(pool.map(download_item, files, parts, plans))
    finally:
        progress.close()
    range_metrics = [metrics for _, metrics in outcomes if metrics is not None]
    result.update(
        download_bytes=sum(count for count, _ in outcomes),
        transfer_seconds=round(time.monotonic() - started, 6),
        range_count=sum(metrics["range_count"] for metrics in range_metrics),
        connections_used=max(
            (metrics["connections_used"] for metrics in range_metrics), default=0
        ),
        resumed_bytes=sum(metrics["resumed_bytes"] for metrics in range_metrics),
        retries=sum(metrics["retries"] for metrics in range_metrics),
    )
    for item, part in zip(files, parts):
        dst = dest / item["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, dst)
    return result


if __name__ == "__main__":
    if not Path("/request.json").is_file() or not Path("/tmp/limited.crt").exists():
        sys.exit("Run via scholar-fetch gcs download")
    try:
        cfg = json.loads(Path("/request.json").read_text())
        (endpoint,) = cfg["targets"]
        client = Storage(
            endpoint,
            cfg["timeout"],
            ssl.create_default_context(cafile="/tmp/limited.crt"),
        )
        print("RESULT", json.dumps(fetch(cfg["job"], client, Path("/out"))), flush=True)
    except (
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        OSError,
        http.client.HTTPException,
    ) as exc:
        sys.exit(f"{type(exc).__name__}  {exc}")
