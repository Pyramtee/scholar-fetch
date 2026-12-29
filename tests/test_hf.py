"""Exercise HF planning, pinned downloads and sandbox boundaries entirely offline."""

import argparse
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
from unittest.mock import Mock, patch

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


# Importing the adapter must not require /request.json or a live HF installation.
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

from scholar_fetch.adapters.hf import HF_SPEC


COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40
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
    "dry_run": True,
    "sha256": None,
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


def repo_info(*items, sha=COMMIT):
    return types.SimpleNamespace(sha=sha, siblings=list(items))


class StreamResponse(io.BytesIO):
    status_code = 200

    def raise_for_status(self):
        pass

    def iter_bytes(self, chunk_size=3):
        self.seek(0)
        while block := self.read(3):
            yield block


class TestHf(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dst = Path(tmp.name)
        self.items = [
            git_item("z.txt", b"zed"),
            git_item("a.txt", b"alpha"),
            git_item("dir/one.txt", b"one"),
            git_item("dir/sub/two.bin", b"two2"),
            git_item("dir2/no.txt", b"no"),
        ]
        self.info = repo_info(*self.items)
        self.api = Mock()
        self.api.repo_info.return_value = self.info
        self.api_factory = self.start_patch(
            patch.object(hf, "HfApi", return_value=self.api)
        )
        self.hub_url = self.start_patch(
            patch.object(
                hf,
                "hf_hub_url",
                return_value="https://huggingface.co/org/repo/file",
            )
        )
        self.get_session = self.start_patch(patch.object(hf, "get_session"))
        self.filter = self.start_patch(
            patch.object(
                hf,
                "filter_repo_objects",
                side_effect=filter_repo_objects,
            )
        )
        self.disk_usage = self.start_patch(
            patch.object(
                hf.shutil,
                "disk_usage",
                return_value=types.SimpleNamespace(free=10**12),
            )
        )
        self.start_patch(patch.dict(os.environ, {"HF_HUB_DOWNLOAD_TIMEOUT": "5"}))

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def stream_session(self, *chunks):
        calls = []

        @contextmanager
        def stream(method, url, **kwargs):
            calls.append((method, url, kwargs))
            yield StreamResponse(b"".join(chunks))

        session = Mock()
        session.stream = stream
        self.get_session.return_value = session
        return calls

    def test_build_job_range_options(self):
        defaults = HF_SPEC.build_job(argparse.Namespace(repo="org/repo"))
        self.assertEqual(defaults["connections"], 0)
        self.assertEqual(defaults["min_split_size"], 8 * 1024 * 1024)
        self.assertEqual(defaults["range_retries"], 3)
        configured = HF_SPEC.build_job(
            argparse.Namespace(
                repo="org/repo",
                connections=4,
                min_split_size=1024,
                range_retries=1,
            )
        )
        self.assertEqual(configured["connections"], 4)
        self.assertEqual(configured["min_split_size"], 1024)
        self.assertEqual(configured["range_retries"], 1)

    def test_import_is_safe_and_guard_lives_in_main(self):
        with patch.object(hf.Path, "is_file", return_value=False):
            with self.assertRaisesRegex(SystemExit, "Run via scholar-fetch"):
                hf.main()
        self.api_factory.assert_not_called()

    def test_main_prints_result_json(self):
        stdout = io.StringIO()
        with (
            patch.object(hf.Path, "is_file", return_value=True),
            patch.object(hf.Path, "exists", return_value=True),
            patch.object(
                hf.Path,
                "read_text",
                return_value=json.dumps({"job": JOB}),
            ),
            patch.object(hf, "fetch", return_value={"commit": COMMIT}) as fetch,
            patch("sys.stdout", stdout),
        ):
            hf.main()
        fetch.assert_called_once_with(JOB)
        self.assertEqual(
            stdout.getvalue(), "RESULT " + json.dumps({"commit": COMMIT}) + "\n"
        )

    def test_whole_repository_plan(self):
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(
            [item["path"] for item in result["files"]],
            ["a.txt", "dir/one.txt", "dir/sub/two.bin", "dir2/no.txt", "z.txt"],
        )
        self.assertEqual(result["commit"], COMMIT)
        self.assertEqual(result["hub_version"], hf.__version__)
        self.api.repo_info.assert_called_once_with(
            repo_id="org/repo",
            repo_type="model",
            revision="main",
            files_metadata=True,
            timeout=30,
        )
        self.filter.assert_called_once()
        self.get_session.assert_not_called()
        self.disk_usage.assert_not_called()

    def test_explicit_file_plan(self):
        result = hf.fetch({**JOB, "files": ["dir/one.txt"]}, self.dst)
        self.assertEqual([item["path"] for item in result["files"]], ["dir/one.txt"])
        self.filter.assert_not_called()

    def test_explicit_directory_plan(self):
        result = hf.fetch({**JOB, "files": ["dir/"]}, self.dst)
        self.assertEqual(
            [item["path"] for item in result["files"]],
            ["dir/one.txt", "dir/sub/two.bin"],
        )
        self.filter.assert_not_called()

    def test_include_exclude_plan(self):
        info = repo_info(
            git_item("README.md", b"readme"),
            git_item("src/a.py", b"py"),
            git_item("src/a.txt", b"txt"),
            git_item("src/ignore.txt", b"ignore"),
            git_item("data.bin", b"bin"),
        )
        self.api.repo_info.return_value = info
        result = hf.fetch(
            {
                **JOB,
                "include": ["src/*", "*.md"],
                "exclude": ["*ignore*"],
            },
            self.dst,
        )
        self.assertEqual(
            [item["path"] for item in result["files"]],
            ["README.md", "src/a.py", "src/a.txt"],
        )
        kwargs = self.filter.call_args.kwargs
        self.assertEqual(kwargs["allow_patterns"], ["src/*", "*.md"])
        self.assertEqual(kwargs["ignore_patterns"], ["*ignore*"])
        self.assertEqual(kwargs["key"](info.siblings[0]), "README.md")

    def test_revision_is_pinned_to_returned_commit(self):
        data = b"pinned"
        item = git_item("pinned.txt", data)
        self.api.repo_info.return_value = repo_info(item, sha=OTHER_COMMIT)
        calls = self.stream_session(data)
        result = hf.fetch({**JOB, "revision": OTHER_COMMIT, "dry_run": False}, self.dst)
        self.assertEqual(result["commit"], OTHER_COMMIT)
        self.assertEqual((self.dst / "pinned.txt").read_bytes(), data)
        self.assertEqual(self.api.repo_info.call_args.kwargs["revision"], OTHER_COMMIT)
        self.hub_url.assert_called_once_with(
            repo_id="org/repo",
            repo_type="model",
            filename="pinned.txt",
            revision=OTHER_COMMIT,
        )
        self.assertEqual(
            calls,
            [
                (
                    "GET",
                    "https://huggingface.co/org/repo/file",
                    {"follow_redirects": True, "timeout": 5},
                )
            ],
        )

    def test_revision_mismatch_is_rejected(self):
        with self.assertRaisesRegex(SystemExit, "提交号与请求不一致"):
            hf.fetch({**JOB, "revision": OTHER_COMMIT}, self.dst)
        self.get_session.assert_not_called()

    def test_regular_git_blob_is_verified(self):
        data = b"hello\n"
        item = git_item("nested/file.txt", data)
        self.api.repo_info.return_value = repo_info(item)
        calls = self.stream_session(data[:2], data[2:])
        result = hf.fetch(
            {
                **JOB,
                "connections": 4,
                "min_split_size": 1,
                "dry_run": False,
            },
            str(self.dst),
        )
        self.assertEqual((self.dst / "nested/file.txt").read_bytes(), data)
        self.assertEqual(result["files"][0]["git_blob"], blob_id(data))
        self.hub_url.assert_called_once_with(
            repo_id="org/repo",
            repo_type="model",
            filename="nested/file.txt",
            revision=COMMIT,
        )
        self.assertEqual(
            calls,
            [
                (
                    "GET",
                    "https://huggingface.co/org/repo/file",
                    {"follow_redirects": True, "timeout": 5},
                )
            ],
        )

    def test_regular_git_blob_rejects_corruption_and_oversize(self):
        data = b"hello"
        self.api.repo_info.return_value = repo_info(git_item("file.txt", data))
        self.stream_session(b"jello")
        with self.assertRaisesRegex(ValueError, "Git 文件与仓库清单不符"):
            hf.fetch({**JOB, "dry_run": False}, self.dst)
        self.assertFalse((self.dst / "file.txt").exists())

        self.stream_session(data + b"!")
        with self.assertRaisesRegex(ValueError, "响应超过清单大小"):
            hf.fetch({**JOB, "dry_run": False}, self.dst)
        self.assertFalse((self.dst / "file.txt").exists())

    def test_lfs_download_uses_commit_and_reports_sha256(self):
        data = b"lfs contents"
        item = lfs_item("weights.bin", data)
        self.api.repo_info.return_value = repo_info(item)
        calls = self.stream_session(data[:5], data[5:])
        result = hf.fetch({**JOB, "dry_run": False}, self.dst)
        self.hub_url.assert_called_once_with(
            repo_id="org/repo",
            repo_type="model",
            filename="weights.bin",
            revision=COMMIT,
        )
        self.assertEqual((self.dst / "weights.bin").read_bytes(), data)
        self.assertEqual(
            result["files"],
            [
                {
                    "path": "weights.bin",
                    "size": len(data),
                    "lfs_sha256": hashlib.sha256(data).hexdigest(),
                }
            ],
        )
        self.assertEqual(len(calls), 1)

    def test_unsafe_repository_paths_are_rejected(self):
        for name in (
            "../escape",
            "/absolute",
            "a/../../escape",
            "a//empty",
            "a/./dot",
            ".cache/hidden",
            ".scholar-fetch/hidden",
            "line\nbreak",
        ):
            with self.subTest(name=name):
                info = repo_info(git_item(name, b"x"))
                with self.assertRaisesRegex(SystemExit, "不支持的文件路径"):
                    hf.plan_repo(info, JOB)

    def test_duplicate_repository_files_are_rejected(self):
        info = repo_info(git_item("same.txt", b"a"), git_item("same.txt", b"b"))
        with self.assertRaisesRegex(SystemExit, "重复文件"):
            hf.plan_repo(info, JOB)

    def test_dry_run_never_downloads(self):
        self.api.repo_info.return_value = repo_info(
            git_item("git.txt", b"git"), lfs_item("lfs.bin", b"lfs")
        )
        result = hf.fetch(JOB, self.dst)
        self.assertEqual(len(result["files"]), 2)
        self.get_session.assert_not_called()
        self.disk_usage.assert_not_called()

    def test_dry_run_includes_multi_range_plan_without_writing_cache(self):
        data = b"x" * (2 * 1024 * 1024)
        item = lfs_item("weights.bin", data)
        self.api.repo_info.return_value = repo_info(
            git_item("git.txt", b"git"), item, lfs_item("small.bin", b"small")
        )

        result = hf.fetch(
            {
                **JOB,
                "connections": 2,
                "min_split_size": 1024 * 1024,
            },
            self.dst,
        )

        self.assertEqual(
            result["range_plans"],
            [
                {
                    "path": "weights.bin",
                    "total": len(data),
                    "connections": 2,
                    "min_split_size": 1024 * 1024,
                    "range_count": 2,
                    "ranges": [
                        {"start": 0, "end": 1024 * 1024 - 1},
                        {"start": 1024 * 1024, "end": len(data) - 1},
                    ],
                }
            ],
        )
        for key in ("range_count", "connections_used", "resumed_bytes", "retries"):
            self.assertNotIn(key, result)
        self.assertFalse((self.dst / ".cache").exists())
        self.get_session.assert_not_called()
        self.disk_usage.assert_not_called()

    def test_legacy_job_uses_default_range_options(self):
        data = b"legacy"
        item = lfs_item("weights.bin", data)
        self.api.repo_info.return_value = repo_info(item)
        legacy_job = {
            key: value
            for key, value in JOB.items()
            if key not in ("connections", "min_split_size", "range_retries")
        }
        calls = self.stream_session(data)

        result = hf.fetch({**legacy_job, "dry_run": False}, self.dst)

        self.assertEqual((self.dst / item.rfilename).read_bytes(), data)
        self.assertEqual(result["download_bytes"], len(data))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("Range", calls[0][2]["headers"])

    def test_max_files_and_max_bytes_are_checked_before_download(self):
        self.api.repo_info.return_value = repo_info(
            git_item("a", b"abc"), git_item("b", b"12345")
        )
        for limits, message in (
            ({"max_files": 1}, "max_files"),
            ({"max_bytes": 7}, "max_bytes"),
        ):
            with self.subTest(limits=limits):
                with self.assertRaisesRegex(ValueError, message):
                    hf.fetch({**JOB, "dry_run": False, **limits}, self.dst)
        self.api.repo_info.assert_called()
        self.disk_usage.assert_not_called()
        self.get_session.assert_not_called()

        result = hf.fetch(
            {
                **JOB,
                "files": ["a"],
                "max_files": 1,
                "max_bytes": 3,
            },
            self.dst,
        )
        self.assertEqual([item["path"] for item in result["files"]], ["a"])

        result = hf.fetch(
            {**JOB, "max_files": 2, "max_bytes": 8},
            self.dst,
        )
        self.assertEqual(len(result["files"]), 2)

    def test_main_redacts_urls_in_exception_chain(self):
        cause = ValueError("inner https://inner.example/private?token=INNER")
        cause.response = types.SimpleNamespace(status_code=403)
        error = RuntimeError("outer https://signed.example/object?signature=OUTER")
        error.__cause__ = cause
        stderr = io.StringIO()
        with (
            patch.object(hf.Path, "is_file", return_value=True),
            patch.object(hf.Path, "exists", return_value=True),
            patch.object(hf.Path, "read_text", return_value=json.dumps({"job": JOB})),
            patch.object(hf, "fetch", side_effect=error),
            patch("sys.stderr", stderr),
        ):
            with self.assertRaises(SystemExit) as raised:
                hf.main()
        self.assertEqual(raised.exception.code, 1)
        output = stderr.getvalue()
        self.assertIn("RuntimeError", output)
        self.assertIn("ValueError 403", output)
        self.assertIn("https://signed.example/…", output)
        self.assertIn("https://inner.example/…", output)
        self.assertNotIn("OUTER", output)
        self.assertNotIn("INNER", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
