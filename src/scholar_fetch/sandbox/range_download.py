"""Shared, resumable HTTP Range download engine used inside the sandbox.

Adapters provide :func:`fetch_chunks`; this module owns range planning, partial
files, retries, progress accounting, and atomic assembly.  A range callback must
raise :class:`RangeUnsupported` for a non-206 response and validate the
``Content-Range`` header before yielding any bytes.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterable,
    Iterator,
    ContextManager,
    cast,
)

if TYPE_CHECKING:
    from .progress import Progress

__all__ = [
    "RangeDownloadError",
    "RangeUnsupported",
    "build_range_plan",
    "download_ranges",
]

MIB = 1024 * 1024
MAX_CONNECTIONS = 16
MAX_RANGE_RETRIES = 10
_STATE_VERSION = 1
_BACKOFF_BASE = 0.05
_BACKOFF_MAX = 0.5

ChunkStream = Iterable[bytes] | ContextManager[Iterable[bytes]]
FetchChunks = Callable[[int, int], ChunkStream]


class RangeUnsupported(RuntimeError):
    """The adapter cannot use Range requests for this object."""


class RangeDownloadError(ValueError):
    """A range response or a persisted partial is invalid."""


class _IncompleteRange(Exception):
    """A response ended before the requested range was complete."""


class _RangeCancelled(Exception):
    """Another worker requested fallback or failed."""


class _FallbackRequested(Exception):
    def __init__(self, error: RangeUnsupported) -> None:
        super().__init__(str(error))
        self.error = error


class _Range:
    __slots__ = ("index", "start", "end")

    def __init__(self, index: int, start: int, end: int) -> None:
        self.index = index
        self.start = start
        self.end = end

    @property
    def size(self) -> int:
        return self.end - self.start + 1


class _PreparedRange:
    __slots__ = ("range", "offset", "digest", "complete")

    def __init__(self, range: _Range, offset: int, digest: str, complete: bool) -> None:
        self.range = range
        self.offset = offset
        self.digest = digest
        self.complete = complete


class _RangeResult:
    __slots__ = ("index", "size", "sha256")

    def __init__(self, index: int, size: int, sha256: str) -> None:
        self.index = index
        self.size = size
        self.sha256 = sha256


class _Transfer:
    """Coordinate range workers and the one-time progress adjustment."""

    def __init__(
        self,
        *,
        progress: Progress | None,
        resumed_bytes: int,
        support_known: bool,
    ) -> None:
        self.progress = progress
        self.resumed_bytes = resumed_bytes
        self.support_known = support_known
        self.progress_resumed = False
        self.download_bytes = 0
        self.retries = 0
        self.lock = threading.RLock()
        self.stop = threading.Event()

    def check_cancelled(self) -> None:
        if self.stop.is_set():
            raise _RangeCancelled

    def resume_progress_locked(self) -> None:
        if (
            self.support_known
            and self.resumed_bytes
            and not self.progress_resumed
            and self.progress is not None
        ):
            self.progress.resume(self.resumed_bytes)
            self.progress_resumed = True

    def ensure_support(self, control_dir: Path) -> None:
        """Publish Range support before adjusting progress or accepting bytes."""

        with self.lock:
            self.check_cancelled()
            if not self.support_known:
                _write_json_atomic(
                    control_dir / "support.json", {"range_supported": True}
                )
                self.support_known = True
            self.resume_progress_locked()

    def request_unsupported(self, error: RangeUnsupported) -> None:
        """Allow fallback only if no worker has accepted a byte."""

        with self.lock:
            if self.support_known or self.download_bytes:
                return
            self.stop.set()
            raise _FallbackRequested(error)

    def record_chunk(self, amount: int) -> None:
        with self.lock:
            self.download_bytes += amount
            if self.progress is not None:
                self.progress.advance(amount)

    def record_retry(self) -> None:
        with self.lock:
            self.retries += 1


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        qualifier = "positive" if minimum == 1 else "non-negative"
        raise ValueError(f"{name} must be a {qualifier} integer")
    return value


def build_range_plan(
    total: int, connections: int, min_split_size: int
) -> dict[str, Any]:
    """Build contiguous inclusive ranges aligned to 1 MiB boundaries.

    ``connections=0`` selects up to 16 connections automatically.  The selected
    connection count is capped by both the requested count and
    ``max(1, total // min_split_size)``.  Rounding the range size up to a whole
    MiB can reduce the final number of ranges for small or uneven files.
    """

    total = _integer(total, "total")
    min_split_size = _integer(min_split_size, "min_split_size", minimum=1)
    if isinstance(connections, bool) or not isinstance(connections, int):
        raise ValueError("connections must be 0 or an integer in 1..16")
    if not 0 <= connections <= MAX_CONNECTIONS:
        raise ValueError("connections must be 0 or an integer in 1..16")

    if total == 0:
        # Empty objects use an explicit no-range plan.  Adapters can therefore
        # create/replace a zero-byte target without issuing an invalid request
        # such as ``bytes=0--1``.
        return {
            "total": 0,
            "connections": 1,
            "min_split_size": min_split_size,
            "range_count": 0,
            "ranges": [],
        }

    requested = MAX_CONNECTIONS if connections == 0 else connections
    effective = min(requested, max(1, total // min_split_size))
    range_size = max(MIB, ((total + effective - 1) // effective + MIB - 1) // MIB * MIB)
    ranges = [
        {"start": start, "end": min(start + range_size, total) - 1}
        for start in range(0, total, range_size)
    ]
    return {
        "total": total,
        "connections": effective,
        "min_split_size": min_split_size,
        "range_count": len(ranges),
        "ranges": ranges,
    }


def _validate_plan(plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(plan, dict):
        raise RangeDownloadError("range plan must be an object")
    try:
        total = _integer(plan["total"], "total")
        connections = _integer(plan["connections"], "connections", minimum=1)
        min_split_size = _integer(plan["min_split_size"], "min_split_size", minimum=1)
        range_count = _integer(plan["range_count"], "range_count")
        raw_ranges = plan["ranges"]
    except KeyError as exc:
        raise RangeDownloadError(f"range plan is missing {exc.args[0]}") from exc
    if connections > MAX_CONNECTIONS:
        raise RangeDownloadError("range plan connections exceed 16")
    if not isinstance(raw_ranges, list) or range_count != len(raw_ranges):
        raise RangeDownloadError("range plan range_count does not match ranges")

    ranges: list[dict[str, int]] = []
    expected_start = 0
    for raw in raw_ranges:
        if not isinstance(raw, dict):
            raise RangeDownloadError("range plan entries must be objects")
        try:
            start = _integer(raw["start"], "range start")
            end = _integer(raw["end"], "range end")
        except KeyError as exc:
            raise RangeDownloadError(f"range entry is missing {exc.args[0]}") from exc
        if start != expected_start or end < start or end >= total:
            raise RangeDownloadError(
                "range plan contains invalid or non-contiguous ranges"
            )
        ranges.append({"start": start, "end": end})
        expected_start = end + 1
    if expected_start != total:
        raise RangeDownloadError("range plan does not cover the declared total")
    return {
        "total": total,
        "connections": connections,
        "min_split_size": min_split_size,
        "range_count": range_count,
        "ranges": ranges,
    }


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Durably replace a JSON control file without exposing partial content."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(
                data, stream, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _part_paths(control_dir: Path, item: _Range) -> tuple[Path, Path]:
    stem = f"range-{item.index:06d}"
    return control_dir / f"{stem}.part", control_dir / f"{stem}.json"


def _empty_digest() -> str:
    return hashlib.sha256(b"").hexdigest()


def _file_hasher(path: Path) -> Any:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(MIB), b""):
            digest.update(block)
    return digest


def _file_digest(path: Path) -> str:
    return _file_hasher(path).hexdigest()


def _part_size(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RangeDownloadError(f"range partial is not a regular file: {path}")
    return info.st_size


def _read_range_state(path: Path, item: _Range) -> dict[str, Any] | None:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RangeDownloadError(f"invalid range control file: {path}") from exc
    if not isinstance(state, dict):
        raise RangeDownloadError(f"invalid range control file: {path}")
    if state.get("version") != _STATE_VERSION or state.get("index") != item.index:
        raise RangeDownloadError(f"range control does not match range {item.index}")
    if state.get("start") != item.start or state.get("end") != item.end:
        raise RangeDownloadError(
            f"range control boundaries changed for range {item.index}"
        )
    return state


def _write_range_state(path: Path, item: _Range, offset: int, digest: str) -> None:
    _write_json_atomic(
        path,
        {
            "version": _STATE_VERSION,
            "index": item.index,
            "start": item.start,
            "end": item.end,
            "downloaded": offset,
            "sha256": digest,
            "complete": offset == item.size,
        },
    )


def _reset_range(control_dir: Path, item: _Range) -> _PreparedRange:
    part, state_path = _part_paths(control_dir, item)
    part.unlink(missing_ok=True)
    digest = _empty_digest()
    _write_range_state(state_path, item, 0, digest)
    return _PreparedRange(item, 0, digest, False)


def _prepare_range(control_dir: Path, item: _Range) -> tuple[_PreparedRange, bool]:
    """Validate a partial by size and, when available, its persisted digest."""

    part, state_path = _part_paths(control_dir, item)
    size = _part_size(part)
    if size is None:
        return _reset_range(control_dir, item), False
    if size > item.size:
        return _reset_range(control_dir, item), False

    try:
        state = _read_range_state(state_path, item)
    except RangeDownloadError:
        # A partial without trustworthy control metadata cannot be safely
        # appended to.  Discard it rather than assembling corrupt content.
        return _reset_range(control_dir, item), False

    actual_digest = _file_digest(part)
    if state is not None:
        downloaded = state.get("downloaded")
        expected_digest = state.get("sha256")
        if (
            isinstance(downloaded, bool)
            or not isinstance(downloaded, int)
            or downloaded != size
            or not isinstance(expected_digest, str)
            or expected_digest != actual_digest
        ):
            return _reset_range(control_dir, item), False
    elif size == 0:
        actual_digest = _empty_digest()

    # A state file with a nonempty, matching digest is evidence that a previous
    # invocation received a validated 206 response.  A bare partial is resumed
    # by size, but is not enough to adjust progress before a current 206.
    support_known = state is not None and size > 0
    _write_range_state(state_path, item, size, actual_digest)
    return _PreparedRange(item, size, actual_digest, size == item.size), support_known


def _support_known(control_dir: Path) -> bool:
    try:
        data = json.loads((control_dir / "support.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("range_supported") is True


@contextmanager
def _chunks(
    fetch_chunks: FetchChunks, start: int, end: int
) -> Iterator[Iterable[bytes]]:
    source = fetch_chunks(start, end)
    if hasattr(source, "__enter__") and hasattr(source, "__exit__"):
        with cast(ContextManager[Iterable[bytes]], source) as chunks:
            yield chunks
        return
    try:
        yield source
    finally:
        close = getattr(source, "close", None)
        if callable(close):
            close()


def _download_range(
    prepared: _PreparedRange,
    fetch_chunks: FetchChunks,
    control_dir: Path,
    transfer: _Transfer,
    retries: int,
    chunk_size: int,
) -> _RangeResult:
    item = prepared.range
    part, state_path = _part_paths(control_dir, item)
    offset = prepared.offset
    digest = _file_hasher(part) if offset else hashlib.sha256()

    for attempt in range(retries + 1):
        transfer.check_cancelled()
        if offset == item.size:
            return _RangeResult(item.index, offset, digest.hexdigest())
        try:
            with _chunks(fetch_chunks, item.start + offset, item.end) as chunks:
                with part.open("ab") as stream:
                    for chunk in chunks:
                        transfer.check_cancelled()
                        if not isinstance(chunk, (bytes, bytearray, memoryview)):
                            raise RangeDownloadError(
                                f"range {item.index} yielded a non-bytes chunk"
                            )
                        block = bytes(chunk)
                        if not block:
                            continue
                        if offset + len(block) > item.size:
                            raise RangeDownloadError(
                                f"range {item.index} response exceeds its planned size"
                            )
                        # The first accepted chunk proves Range support.  Do
                        # this before writing so fallback can never race a
                        # successful transfer.
                        transfer.ensure_support(control_dir)
                        stream.write(block)
                        stream.flush()
                        digest.update(block)
                        offset += len(block)
                        _write_range_state(state_path, item, offset, digest.hexdigest())
                        transfer.record_chunk(len(block))
            if offset != item.size:
                raise _IncompleteRange(
                    f"range {item.index} ended at {offset}/{item.size} bytes"
                )
            return _RangeResult(item.index, offset, digest.hexdigest())
        except RangeUnsupported as exc:
            try:
                transfer.request_unsupported(exc)
            except _FallbackRequested:
                raise
            transfer.stop.set()
            raise
        except _RangeCancelled:
            raise
        except (
            _IncompleteRange,
            OSError,
            EOFError,
            http.client.HTTPException,
            RuntimeError,
        ):
            if attempt >= retries:
                transfer.stop.set()
                raise
            transfer.record_retry()
            delay = min(_BACKOFF_MAX, _BACKOFF_BASE * (2**attempt))
            time.sleep(delay)
        except Exception:
            transfer.stop.set()
            raise

    raise AssertionError("unreachable range retry state")


def _assemble(
    target: Path,
    control_dir: Path,
    ranges: list[_Range],
    results: dict[int, _RangeResult],
    total: int,
    chunk_size: int,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            written = 0
            for item in ranges:
                result = results[item.index]
                part, _ = _part_paths(control_dir, item)
                if result.size != item.size or _part_size(part) != item.size:
                    raise RangeDownloadError(f"range {item.index} is incomplete")
                if _file_digest(part) != result.sha256:
                    raise RangeDownloadError(
                        f"range {item.index} partial was corrupted"
                    )
                with part.open("rb") as source:
                    while block := source.read(chunk_size):
                        output.write(block)
                        written += len(block)
            if written != total:
                raise RangeDownloadError(
                    f"assembled size {written} does not match planned size {total}"
                )
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _cleanup(control_dir: Path) -> None:
    shutil.rmtree(control_dir)


def _fallback_result(
    fallback: Callable[[Progress | None], int] | None,
    progress: Progress | None,
    total: int,
) -> int:
    if fallback is None:
        raise RangeUnsupported("server does not support Range downloads")
    downloaded = fallback(progress)
    if (
        isinstance(downloaded, bool)
        or not isinstance(downloaded, int)
        or not 0 <= downloaded <= total
    ):
        raise RangeDownloadError(
            "single-stream fallback returned an invalid byte count"
        )
    return downloaded


def download_ranges(
    plan: dict[str, Any],
    fetch_chunks: FetchChunks,
    target: str | Path,
    control_path: str | Path,
    progress: Progress | None = None,
    retries: int = 3,
    fallback: Callable[[Progress | None], int] | None = None,
    chunk_size: int = MIB,
    verify: Callable[[Path], None] | None = None,
) -> dict[str, int]:
    """Download a planned object with resumable, concurrent Range requests.

    ``fetch_chunks(start, end)`` returns an iterable/context manager of byte
    chunks for the inclusive range.  It must raise :class:`RangeUnsupported`
    for non-206 responses and validate ``Content-Range`` before yielding.

    ``fallback(progress)`` is called only when Range is unsupported before any
    byte is accepted.  The adapter-owned callback writes ``target`` and returns
    the number of newly downloaded bytes.  Partial range files are retained on
    failure and removed after successful assembly or fallback.  ``verify`` is
    called with the assembled target before cleanup; if it raises, both the
    target and range controls are retained.  A valid persisted plan is reused
    when its total matches, regardless of Range tuning; a changed total causes
    old controls and partials to be discarded before replanning.
    """

    normalized = _validate_plan(plan)
    retries = _integer(retries, "retries")
    if retries > MAX_RANGE_RETRIES:
        raise ValueError("retries must be in 0..10")
    chunk_size = _integer(chunk_size, "chunk_size", minimum=1)
    if not callable(fetch_chunks):
        raise TypeError("fetch_chunks must be callable")
    if fallback is not None and not callable(fallback):
        raise TypeError("fallback must be callable")
    if verify is not None and not callable(verify):
        raise TypeError("verify must be callable")

    target = Path(target)
    control_path = Path(control_path)
    control_dir = control_path.parent / control_path.stem
    target_absolute = Path(os.path.abspath(target))
    control_absolute = Path(os.path.abspath(control_dir))
    if (
        target_absolute == control_absolute
        or control_absolute in target_absolute.parents
    ):
        raise RangeDownloadError(
            "target must not be inside the range control directory"
        )
    if target.exists() and target.is_dir():
        raise RangeDownloadError("target must be a file path")

    control_dir.mkdir(parents=True, exist_ok=True)
    plan_path = control_dir / "plan.json"
    if plan_path.exists():
        try:
            saved_plan = _validate_plan(
                json.loads(plan_path.read_text(encoding="utf-8"))
            )
        except (ValueError, OSError, UnicodeError):
            saved_plan = None
        if saved_plan is not None and saved_plan["total"] == normalized["total"]:
            # Range tuning is not part of output task identity.  Resume the
            # persisted layout even when --connections/--min-split-size changed.
            normalized = saved_plan
        else:
            # A different object size (or corrupt plan) invalidates every
            # partial.  Replan rather than mixing old range boundaries in.
            shutil.rmtree(control_dir)
            control_dir.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(plan_path, normalized)
    else:
        _write_json_atomic(plan_path, normalized)

    ranges = [
        _Range(index, raw["start"], raw["end"])
        for index, raw in enumerate(normalized["ranges"])
    ]
    prepared: dict[int, _PreparedRange] = {}
    resumed_bytes = 0
    support_known = _support_known(control_dir)
    for item in ranges:
        state, partial_support = _prepare_range(control_dir, item)
        prepared[item.index] = state
        resumed_bytes += state.offset
        support_known = support_known or partial_support

    pending = [item for item in ranges if not prepared[item.index].complete]
    # Persisted evidence permits an all-complete resume to adjust progress
    # without networking.  If any request remains, wait for a current validated
    # 206 so a newly unsupported server can still use the single-stream path
    # with the original progress total.
    transfer = _Transfer(
        progress=progress,
        resumed_bytes=resumed_bytes,
        support_known=support_known or not pending,
    )
    if not pending:
        with transfer.lock:
            transfer.resume_progress_locked()

    results = {
        item.index: _RangeResult(
            item.index, prepared[item.index].offset, prepared[item.index].digest
        )
        for item in ranges
        if prepared[item.index].complete
    }
    if pending:
        connections_used = min(normalized["connections"], len(pending))
        with ThreadPoolExecutor(max_workers=connections_used) as pool:
            futures = {
                pool.submit(
                    _download_range,
                    prepared[item.index],
                    fetch_chunks,
                    control_dir,
                    transfer,
                    retries,
                    chunk_size,
                ): item
                for item in pending
            }
            failure: Exception | None = None
            unsupported: RangeUnsupported | None = None
            for future in as_completed(futures):
                try:
                    result = future.result()
                    results[result.index] = result
                except _FallbackRequested as exc:
                    unsupported = exc.error
                except _RangeCancelled:
                    pass
                except Exception as exc:
                    if failure is None:
                        failure = exc
        if failure is not None:
            raise failure
        if unsupported is not None:
            if transfer.support_known or transfer.download_bytes:
                raise unsupported
            if fallback is None:
                raise unsupported
            # Range partials cannot be reused by the single-stream fallback.
            # Remove them before the fallback allocates its own partial file.
            _cleanup(control_dir)
            downloaded = _fallback_result(fallback, progress, normalized["total"])
            if verify is not None:
                verify(target)
            return {
                "download_bytes": downloaded,
                "resumed_bytes": 0,
                "range_count": normalized["range_count"],
                "connections_used": 1,
                "retries": transfer.retries,
            }
    else:
        connections_used = 0

    _assemble(target, control_dir, ranges, results, normalized["total"], chunk_size)
    if verify is not None:
        verify(target)
    _cleanup(control_dir)
    return {
        "download_bytes": transfer.download_bytes,
        "resumed_bytes": resumed_bytes,
        "range_count": normalized["range_count"],
        "connections_used": connections_used,
        "retries": transfer.retries,
    }
