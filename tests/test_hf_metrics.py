"""Offline HF transfer metrics and progress tests."""

import fnmatch
import hashlib
import importlib
import io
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
    "dry_run": False,
    "sha256": None,
    "quiet": True,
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
    status_code = 200

    def raise_for_status(self):
        pass

    def iter_bytes(self, chunk_size=2):
        self.seek(0)
        while block := self.read(2):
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
        @contextmanager
        def stream(method, url, **kwargs):
            yield StreamResponse(bodies[url.rsplit("/", 1)[-1]])

        session = Mock()
        session.stream = stream
        self.get_session.return_value = session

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
