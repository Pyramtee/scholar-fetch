"""Offline HF transfer metrics and progress tests."""

import fnmatch
import hashlib
import importlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.sandbox.progress import Progress


def no_network(*args, **kwargs):
    raise AssertionError("HF network access must be mocked")


def filter_repo_objects(items, allow_patterns=None, ignore_patterns=None, key=None):
    key = key or (lambda item: item)
    selected = []
    for item in items:
        name = key(item)
        if allow_patterns and not any(
            fnmatch.fnmatchcase(name, pattern) for pattern in allow_patterns
        ):
            continue
        if ignore_patterns and any(
            fnmatch.fnmatchcase(name, pattern) for pattern in ignore_patterns
        ):
            continue
        selected.append(item)
    return selected


hub = types.ModuleType("huggingface_hub")
hub.__version__ = "test-hub"
hub.HfApi = no_network
hub.hf_hub_url = no_network
utils = types.ModuleType("huggingface_hub.utils")
utils.filter_repo_objects = no_network
utils.get_session = no_network
hub.utils = utils
with patch.dict(
    sys.modules,
    {"huggingface_hub": hub, "huggingface_hub.utils": utils},
):
    hf = importlib.import_module("scholar_fetch.hf_adapter")


COMMIT = "a" * 40
JOB = {
    "repo": "org/repo",
    "repo_type": "model",
    "revision": "main",
    "files": [],
    "include": None,
    "exclude": None,
    "workers": 2,
    "connections": 0,
    "min_split_size": 8 * 1024 * 1024,
    "range_retries": 3,
    "dry_run": False,
    "sha256": None,
    "quiet": True,
}
COMMON = {"repo_id": JOB["repo"], "repo_type": JOB["repo_type"]}
RANGE_JOB = {
    **JOB,
    "connections": 2,
    "min_split_size": 1024 * 1024,
    "range_retries": 0,
}


def blob_id(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def git_item(name, data):
    return types.SimpleNamespace(
        rfilename=name,
        size=len(data),
        blob_id=blob_id(data),
        lfs=None,
    )


def lfs_item(name, data):
    return types.SimpleNamespace(
        rfilename=name,
        size=len(data),
        blob_id=blob_id(b"pointer"),
        lfs=types.SimpleNamespace(sha256=hashlib.sha256(data).hexdigest()),
    )


def repo_info(*items):
    return types.SimpleNamespace(sha=COMMIT, siblings=list(items))


class StreamResponse(io.BytesIO):
    def __init__(self, body=b"", *, status_code=200, headers=None, chunk_size=2):
        super().__init__(body)
        self.status_code = status_code
        self.headers = headers or {}
        self.chunk_size = chunk_size

    def raise_for_status(self):
        pass

    def iter_bytes(self, chunk_size=2):
        self.seek(0)
        while block := self.read(self.chunk_size):
            yield block


class HfMetricsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dst = Path(temporary.name)
        self.api = Mock()
        self.api_factory = self.start_patch(
            patch.object(hf, "HfApi", return_value=self.api)
        )
        self.hub_url = self.start_patch(
            patch.object(
                hf,
                "hf_hub_url",
                side_effect=lambda **kwargs: (
                    "https://huggingface.co/org/repo/" + kwargs["filename"]
                ),
            )
        )
        self.get_session = self.start_patch(patch.object(hf, "get_session"))
        self.start_patch(
            patch.object(
                hf,
                "filter_repo_objects",
                side_effect=filter_repo_objects,
            )
        )
        self.start_patch(
            patch.object(
                hf.shutil,
                "disk_usage",
                return_value=types.SimpleNamespace(free=10**12),
            )
        )
        self.start_patch(patch.dict(os.environ, {"HF_HUB_DOWNLOAD_TIMEOUT": "5"}))
        self.progress_class = self.start_patch(patch.object(hf, "Progress"))
        self.clock = Mock(side_effect=[100.0, 102.5])
        self.start_patch(
            patch.object(hf, "time", types.SimpleNamespace(monotonic=self.clock))
        )

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def stream_session(self, bodies):
        calls = []

        @contextmanager
        def stream(method, url, **kwargs):
            calls.append((method, url, kwargs))
            response = bodies[url.rsplit("/", 1)[-1]]
            if callable(response):
                response = response(kwargs)
            yield (
                response
                if isinstance(response, StreamResponse)
                else StreamResponse(response)
            )

        session = Mock()
        session.stream = stream
        self.get_session.return_value = session
        return calls

    def range_response(self, data, *, status_code=206, content_range=True):
        def response(kwargs):
            value = kwargs["headers"]["Range"].removeprefix("bytes=")
            start, end = (int(part) for part in value.split("-", 1))
            headers = {}
            if content_range:
                headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            return StreamResponse(
                data[start : end + 1],
                status_code=status_code,
                headers=headers,
                chunk_size=64 * 1024,
            )

        return response

    def write_lfs_partial(self, item, data):
        part = hf.lfs_partial_path(COMMON, COMMIT, item, self.dst)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data)
        return part

    def test_git_metrics_count_streamed_bytes_and_elapsed_time(self):
        data = b"abcdef"
        self.api.repo_info.return_value = repo_info(git_item("file.txt", data))
        self.stream_session({"file.txt": data})
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(result["download_bytes"], len(data))
        self.assertEqual(result["transfer_seconds"], 2.5)
        self.assertEqual((self.dst / "file.txt").read_bytes(), data)
        self.progress_class.assert_called_once_with(JOB, len(data))
        progress = self.progress_class.return_value
        self.assertEqual(progress.advance.call_args_list, [call(2), call(2), call(2)])
        progress.close.assert_called_once_with()

    def test_lfs_metrics_count_streamed_file_bytes(self):
        data = b"lfs contents"
        self.api.repo_info.return_value = repo_info(lfs_item("weights.bin", data))
        self.stream_session({"weights.bin": data})
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(result["download_bytes"], len(data))
        self.assertEqual(result["transfer_seconds"], 2.5)
        self.assertEqual((self.dst / "weights.bin").read_bytes(), data)
        self.hub_url.assert_called_once_with(
            repo_id="org/repo",
            repo_type="model",
            filename="weights.bin",
            revision=COMMIT,
        )
        self.assertEqual(
            self.progress_class.return_value.advance.call_args_list,
            [call(2) for _ in range(len(data) // 2)],
        )
        self.progress_class.return_value.close.assert_called_once_with()

    def test_lfs_multi_range_download_verifies_and_cleans_controls(self):
        data = bytes(range(256)) * (2 * 1024 * 1024 // 256)
        item = lfs_item("weights.bin", data)
        self.api.repo_info.return_value = repo_info(item)
        calls = self.stream_session({"weights.bin": self.range_response(data)})

        result = hf.fetch(RANGE_JOB, self.dst)

        self.assertEqual(result["download_bytes"], len(data))
        self.assertEqual(result["range_count"], 2)
        self.assertEqual(result["connections_used"], 2)
        self.assertEqual(result["resumed_bytes"], 0)
        self.assertEqual(result["retries"], 0)
        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.hub_url.assert_called_once_with(
            repo_id="org/repo",
            repo_type="model",
            filename="weights.bin",
            revision=COMMIT,
        )
        self.assertEqual(
            {call[2]["headers"]["Range"] for call in calls},
            {"bytes=0-1048575", "bytes=1048576-2097151"},
        )
        progress = self.progress_class.return_value
        self.assertEqual(
            sum(update.args[0] for update in progress.advance.call_args_list),
            len(data),
        )
        progress.resume.assert_not_called()
        progress.close.assert_called_once_with()
        control = hf.range_control_path(COMMON, COMMIT, item, self.dst)
        self.assertEqual(control, hf.range_control_path(COMMON, COMMIT, item, self.dst))
        self.assertEqual(control.parent, self.dst / ".cache" / "ranges")
        self.assertFalse(control.with_suffix("").exists())

    def test_multi_range_preflight_reserves_space_for_assembly(self):
        data = bytes(range(256)) * (2 * 1024 * 1024 // 256)
        self.api.repo_info.return_value = repo_info(lfs_item("weights.bin", data))
        hf.shutil.disk_usage.return_value.free = len(data) + 1

        with self.assertRaisesRegex(SystemExit, "暂存空间不足"):
            hf.fetch(RANGE_JOB, self.dst)

        self.get_session.assert_not_called()

    def test_range_metrics_are_aggregated_across_files(self):
        data_by_name = {
            "a.bin": b"a" * (2 * 1024 * 1024),
            "b.bin": b"b" * (3 * 1024 * 1024),
        }
        self.api.repo_info.return_value = repo_info(
            *(lfs_item(name, data) for name, data in data_by_name.items())
        )
        actual = {
            "a.bin": {
                "connections_used": 2,
                "resumed_bytes": 100,
                "retries": 3,
            },
            "b.bin": {
                "connections_used": 3,
                "resumed_bytes": 200,
                "retries": 4,
            },
        }

        def download_ranges(plan, fetch_chunks, target, **kwargs):
            name = Path(target).name
            (self.dst / name).write_bytes(data_by_name[name])
            return {
                "download_bytes": len(data_by_name[name]),
                "range_count": plan["range_count"],
                **actual[name],
            }

        with patch.object(hf, "download_ranges", side_effect=download_ranges) as engine:
            result = hf.fetch({**RANGE_JOB, "connections": 3}, self.dst)

        self.assertEqual(engine.call_count, 2)
        self.assertEqual(result["download_bytes"], sum(map(len, data_by_name.values())))
        self.assertEqual(result["range_count"], 5)
        self.assertEqual(result["connections_used"], 3)
        self.assertEqual(result["resumed_bytes"], 300)
        self.assertEqual(result["retries"], 7)

    def test_lfs_multi_range_unsupported_falls_back_to_single_stream(self):
        data = b"x" * (2 * 1024 * 1024)
        item = lfs_item("weights.bin", data)
        self.api.repo_info.return_value = repo_info(item)

        def response(kwargs):
            if "Range" in kwargs["headers"]:
                return StreamResponse(data, status_code=200, chunk_size=64 * 1024)
            return StreamResponse(data, chunk_size=64 * 1024)

        calls = self.stream_session({"weights.bin": response})

        result = hf.fetch(RANGE_JOB, self.dst)

        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertEqual(result["download_bytes"], len(data))
        self.assertEqual(result["range_count"], 2)
        self.assertEqual(result["connections_used"], 1)
        self.assertEqual(result["resumed_bytes"], 0)
        self.assertEqual(result["retries"], 0)
        self.assertTrue(any("Range" in kwargs["headers"] for _, _, kwargs in calls))
        self.assertTrue(any("Range" not in kwargs["headers"] for _, _, kwargs in calls))
        progress = self.progress_class.return_value
        self.assertEqual(
            sum(update.args[0] for update in progress.advance.call_args_list),
            len(data),
        )
        control = hf.range_control_path(COMMON, COMMIT, item, self.dst)
        self.assertFalse(control.with_suffix("").exists())

    def test_lfs_multi_range_rejects_invalid_content_range(self):
        data = b"x" * (2 * 1024 * 1024)
        item = lfs_item("weights.bin", data)
        self.api.repo_info.return_value = repo_info(item)
        calls = self.stream_session(
            {"weights.bin": self.range_response(data, content_range=False)}
        )

        with self.assertRaisesRegex(ValueError, "Content-Range"):
            hf.fetch(RANGE_JOB, self.dst)

        self.assertFalse((self.dst / item.rfilename).exists())
        self.assertTrue(calls)
        self.assertTrue(all("Range" in kwargs["headers"] for _, _, kwargs in calls))

    def test_lfs_multi_range_checksum_failure_discards_assembled_target(self):
        expected = b"a" * (2 * 1024 * 1024)
        received = b"b" * len(expected)
        item = lfs_item("weights.bin", expected)
        self.api.repo_info.return_value = repo_info(item)
        self.stream_session({"weights.bin": self.range_response(received)})

        with self.assertRaisesRegex(ValueError, "LFS 文件与仓库清单不符"):
            hf.fetch(RANGE_JOB, self.dst)

        self.assertFalse((self.dst / item.rfilename).exists())

    def test_lfs_range_resume_requests_and_counts_only_the_suffix(self):
        data = b"abcdefghij"
        item = lfs_item("weights.bin", data)
        part = self.write_lfs_partial(item, data[:4])
        progress = Mock()
        calls = self.stream_session(
            {
                "weights.bin": StreamResponse(
                    data[4:],
                    status_code=206,
                    headers={"Content-Range": "bytes 4-9/10"},
                )
            }
        )

        downloaded = hf.lfs_file(COMMON, COMMIT, item, self.dst, progress)

        self.assertEqual(downloaded, 6)
        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertFalse(part.exists())
        self.assertEqual(calls[0][2]["headers"]["Range"], "bytes=4-")
        self.assertEqual(
            progress.method_calls,
            [call.resume(4), call.advance(2), call.advance(2), call.advance(2)],
        )
        progress.add_total.assert_not_called()

    def test_lfs_ignored_range_restarts_and_restores_progress_total(self):
        data = b"abcdefghij"
        item = lfs_item("weights.bin", data)
        part = self.write_lfs_partial(item, data[:4])
        progress = Mock()
        calls = self.stream_session({"weights.bin": data})

        downloaded = hf.lfs_file(COMMON, COMMIT, item, self.dst, progress)

        self.assertEqual(downloaded, len(data))
        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertFalse(part.exists())
        self.assertEqual(calls[0][2]["headers"]["Range"], "bytes=4-")
        self.assertEqual(
            progress.method_calls,
            [call.resume(4), call.add_total(4)]
            + [call.advance(2) for _ in range(len(data) // 2)],
        )

    def test_lfs_complete_partial_is_reused_without_network(self):
        data = b"abcdefghij"
        item = lfs_item("weights.bin", data)
        part = self.write_lfs_partial(item, data)
        progress = Mock()

        downloaded = hf.lfs_file(COMMON, COMMIT, item, self.dst, progress)

        self.assertEqual(downloaded, 0)
        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertFalse(part.exists())
        self.get_session.assert_not_called()
        progress.resume.assert_called_once_with(len(data))
        progress.advance.assert_not_called()
        progress.add_total.assert_not_called()

    def test_lfs_corrupt_complete_partial_is_discarded_before_restart(self):
        data = b"abcdefghij"
        item = lfs_item("weights.bin", data)
        part = self.write_lfs_partial(item, b"x" * len(data))
        progress = Mock()
        calls = self.stream_session({"weights.bin": data})

        downloaded = hf.lfs_file(COMMON, COMMIT, item, self.dst, progress)

        self.assertEqual(downloaded, len(data))
        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertFalse(part.exists())
        self.assertNotIn("Range", calls[0][2]["headers"])
        progress.resume.assert_not_called()
        progress.add_total.assert_not_called()
        self.assertEqual(
            progress.advance.call_args_list,
            [call(2) for _ in range(len(data) // 2)],
        )

    def test_lfs_oversize_partial_is_discarded_before_restart(self):
        data = b"abcdefghij"
        item = lfs_item("weights.bin", data)
        part = self.write_lfs_partial(item, data + b"extra")
        progress = Mock()
        calls = self.stream_session({"weights.bin": data})

        downloaded = hf.lfs_file(COMMON, COMMIT, item, self.dst, progress)

        self.assertEqual(downloaded, len(data))
        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertFalse(part.exists())
        self.assertNotIn("Range", calls[0][2]["headers"])
        progress.resume.assert_not_called()

    def test_lfs_corrupt_resume_is_removed_after_checksum_failure(self):
        data = b"abcdefghij"
        item = lfs_item("weights.bin", data)
        part = self.write_lfs_partial(item, b"xxxx")
        self.stream_session(
            {
                "weights.bin": StreamResponse(
                    data[4:],
                    status_code=206,
                    headers={"Content-Range": "bytes 4-9/10"},
                )
            }
        )

        with self.assertRaisesRegex(ValueError, "LFS 文件与仓库清单不符"):
            hf.lfs_file(COMMON, COMMIT, item, self.dst, Mock())

        self.assertFalse(part.exists())
        self.assertFalse((self.dst / item.rfilename).exists())

    def test_interrupted_lfs_transfer_keeps_partial_and_flushes_progress(self):
        data = b"abcdefgh"
        item = lfs_item("weights.bin", data)
        now = [0.0]

        class InterruptedResponse(StreamResponse):
            def iter_bytes(self, chunk_size=2):
                self.seek(0)
                yield self.read(2)
                now[0] = 0.01
                yield self.read(2)
                raise OSError("interrupted")

        self.stream_session({"weights.bin": InterruptedResponse(data)})
        self.api.repo_info.return_value = repo_info(item)
        stream = io.StringIO()
        job = {**JOB, "quiet": False, "progress_tty": True}
        self.progress_class.side_effect = lambda job, total: Progress(
            job, total, stream, clock=lambda: now[0]
        )

        with self.assertRaisesRegex(OSError, "interrupted"):
            hf.fetch(job, self.dst)

        part = hf.lfs_partial_path(COMMON, COMMIT, item, self.dst)
        self.assertEqual(part.read_bytes(), data[:4])
        self.assertFalse((self.dst / item.rfilename).exists())
        events = [
            json.loads(line[len("PROGRESS ") :])
            for line in stream.getvalue().splitlines()
        ]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["done"], 4)
        self.assertEqual(events[-1]["total"], len(data))

    def test_concurrent_lfs_files_account_for_reused_and_partial_bytes(self):
        resumed_data = b"abcdefgh"
        reused_data = b"123456"
        fresh_data = b"0123456789"
        resumed = lfs_item("resumed.bin", resumed_data)
        reused = lfs_item("reused.bin", reused_data)
        fresh = lfs_item("fresh.bin", fresh_data)
        self.write_lfs_partial(resumed, resumed_data[:4])
        self.write_lfs_partial(reused, reused_data)
        calls = self.stream_session(
            {
                "resumed.bin": StreamResponse(
                    resumed_data[4:],
                    status_code=206,
                    headers={"Content-Range": "bytes 4-7/8"},
                ),
                "fresh.bin": fresh_data,
            }
        )
        self.api.repo_info.return_value = repo_info(resumed, reused, fresh)
        stream = io.StringIO()
        job = {**JOB, "quiet": False, "progress_tty": True}
        self.progress_class.side_effect = lambda job, total: Progress(
            job, total, stream, clock=lambda: 0.0
        )

        result = hf.fetch(job, self.dst)

        needed = len(resumed_data) - 4 + len(fresh_data)
        self.assertEqual(result["download_bytes"], needed)
        self.progress_class.assert_called_once_with(
            job, len(resumed_data) + len(reused_data) + len(fresh_data)
        )
        self.assertEqual(
            {url.rsplit("/", 1)[-1] for _, url, _ in calls},
            {"resumed.bin", "fresh.bin"},
        )
        for item, data in (
            (resumed, resumed_data),
            (reused, reused_data),
            (fresh, fresh_data),
        ):
            self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        events = [
            json.loads(line[len("PROGRESS ") :])
            for line in stream.getvalue().splitlines()
        ]
        self.assertEqual(events[-1]["done"], needed)
        self.assertEqual(events[-1]["total"], needed)
        self.assertEqual(events[-1]["eta"], 0.0)
        self.assertTrue(all(event["done"] <= event["total"] for event in events))
        self.assertEqual(
            [event["done"] for event in events],
            sorted(event["done"] for event in events),
        )

    def test_mixed_git_and_lfs_metrics_are_aggregated(self):
        git_data = b"abc"
        lfs_data = b"12345"
        self.api.repo_info.return_value = repo_info(
            git_item("git.txt", git_data), lfs_item("lfs.bin", lfs_data)
        )
        self.stream_session({"git.txt": git_data, "lfs.bin": lfs_data})
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(result["download_bytes"], len(git_data) + len(lfs_data))
        self.progress_class.assert_called_once_with(JOB, len(git_data) + len(lfs_data))
        updates = self.progress_class.return_value.advance.call_args_list
        self.assertEqual(sum(args[0][0] for args in updates), result["download_bytes"])

    def test_reused_git_and_lfs_files_are_not_counted(self):
        git_data = b"git"
        lfs_data = b"lfs"
        self.api.repo_info.return_value = repo_info(
            git_item("git.txt", git_data), lfs_item("lfs.bin", lfs_data)
        )
        (self.dst / "git.txt").write_bytes(git_data)
        (self.dst / "lfs.bin").write_bytes(lfs_data)
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(result["download_bytes"], 0)
        self.assertEqual(result["transfer_seconds"], 0.0)
        self.get_session.assert_not_called()
        self.progress_class.assert_called_once_with(JOB, 0)
        self.progress_class.return_value.advance.assert_not_called()
        self.progress_class.return_value.close.assert_called_once_with()

    def test_invalid_reused_file_is_downloaded_again(self):
        data = b"correct"
        self.api.repo_info.return_value = repo_info(git_item("file.txt", data))
        (self.dst / "file.txt").write_bytes(b"wrong!!")
        self.stream_session({"file.txt": data})
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(result["download_bytes"], len(data))
        self.assertEqual((self.dst / "file.txt").read_bytes(), data)
        self.get_session.assert_called_once()

    def test_dry_run_does_not_add_transfer_metrics(self):
        self.api.repo_info.return_value = repo_info(git_item("file.txt", b"data"))
        result = hf.fetch({**JOB, "dry_run": True}, self.dst)
        self.assertNotIn("download_bytes", result)
        self.assertNotIn("transfer_seconds", result)
        self.progress_class.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
