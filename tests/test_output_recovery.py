"""Offline recovery and destination-safety checks for output publication."""

import base64
import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import scholar_fetch
from scholar_fetch import output
from scholar_fetch.errors import ChecksumMismatch, OutputConflict, ScholarFetchError
from scholar_fetch.packages import private, sha256


class OutputRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.stage = self.base / "stage"
        self.dest = self.base / "dest"
        self.stage.mkdir(mode=0o700)
        self.dest.mkdir(mode=0o700)

    def write_stage(self, relative="tiny", content=b"ok"):
        path = self.stage / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def result(self, relative="tiny", content=b"ok", **fields):
        return {
            "files": [
                {
                    "path": relative,
                    "size": len(content),
                    **fields,
                }
            ]
        }

    def manifest_data(self):
        (self.dest / "tiny").write_bytes(b"ok")
        return {
            "schema_version": 1,
            "app_version": scholar_fetch.__version__,
            "files": [
                {
                    "path": "tiny",
                    "size": 2,
                    "sha256": sha256(self.dest / "tiny"),
                }
            ],
        }

    def write_manifest(self, data, relative=".scholar-fetch/task/manifest.json"):
        path = self.dest / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def assert_invalid_manifest(self, data):
        manifest = self.write_manifest(data)
        with self.assertRaises((ScholarFetchError, ValueError)):
            output.verify(manifest)

    def test_preflight_creates_destination_and_metadata_without_lock(self):
        target = self.base / "new" / "output"
        resolved = output.preflight_destination(target)
        self.assertEqual(resolved, target.resolve())
        self.assertTrue(resolved.is_dir())
        self.assertEqual(resolved.stat().st_mode & 0o777, 0o700)
        self.assertEqual((resolved / ".scholar-fetch").stat().st_mode & 0o777, 0o700)
        self.assertFalse((resolved / ".scholar-fetch" / "lock").exists())

        normalized = output.preflight_destination(
            self.base / "unused" / ".." / "normalized"
        )
        self.assertEqual(normalized, self.base / "normalized")

    def test_preflight_rejects_writable_foreign_and_symlink_paths(self):
        self.dest.chmod(0o777)
        with self.assertRaises(ValueError):
            output.preflight_destination(self.dest)
        self.dest.chmod(0o700)

        with patch.object(output.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(ValueError):
                output.preflight_destination(self.dest)

        alias = self.base / "alias"
        alias.symlink_to(self.dest, target_is_directory=True)
        with self.assertRaises(ValueError):
            output.preflight_destination(alias)
        with self.assertRaises(ValueError):
            output.preflight_destination(alias / ".." / "output")

        real_parent = self.base / "real-parent"
        real_parent.mkdir()
        parent_alias = self.base / "parent-alias"
        parent_alias.symlink_to(real_parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            output.preflight_destination(parent_alias / "output")

    def test_recover_stage_removes_crash_hardlink(self):
        src = self.write_stage()
        os.link(src, self.dest / "tiny")
        self.assertEqual(src.stat().st_nlink, 2)

        output.recover_stage(self.stage, self.dest)

        self.assertFalse(src.exists())
        self.assertEqual((self.dest / "tiny").read_bytes(), b"ok")
        self.assertEqual((self.dest / "tiny").stat().st_nlink, 1)
        output.check_tree(self.stage)

    def test_recover_stage_rejects_missing_or_different_destination(self):
        src = self.write_stage()
        outside = self.base / "outside"
        os.link(src, outside)
        with self.assertRaises(ValueError):
            output.recover_stage(self.stage, self.dest)
        self.assertTrue(src.exists())

        (self.dest / "tiny").write_bytes(b"different")
        with self.assertRaises(ValueError):
            output.recover_stage(self.stage, self.dest)
        self.assertTrue(src.exists())
        self.assertEqual((self.dest / "tiny").read_bytes(), b"different")

    def test_publish_reuses_identical_file_and_rejects_conflict(self):
        self.write_stage()
        first = self.result()
        output.publish(self.stage, self.dest, first, None)
        target = self.dest / "tiny"
        original_inode = target.stat().st_ino

        self.write_stage()
        second = self.result()
        output.publish(self.stage, self.dest, second, None)
        self.assertEqual(target.stat().st_ino, original_inode)
        self.assertTrue((self.stage / "tiny").exists())

        self.write_stage(content=b"no")
        with self.assertRaises(OutputConflict):
            output.publish(self.stage, self.dest, self.result(content=b"no"), None)
        self.assertEqual(target.read_bytes(), b"ok")

    def test_checksum_mismatch_uses_typed_error(self):
        self.write_stage()
        with self.assertRaises(ChecksumMismatch):
            output.publish(self.stage, self.dest, self.result(), "0" * 64)
        self.assertFalse((self.dest / "tiny").exists())

        manifest = self.write_manifest(self.manifest_data())
        (self.dest / "tiny").write_bytes(b"changed")
        with self.assertRaises(ChecksumMismatch):
            output.verify(manifest)

    def test_publish_parent_replacement_remains_dirfd_anchored(self):
        self.write_stage("sub/tiny")
        (self.dest / "sub").mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        real_link = os.link

        def replace_parent(src, dst, **kwargs):
            os.rename(self.dest / "sub", self.dest / "original")
            (self.dest / "sub").symlink_to(outside, target_is_directory=True)
            return real_link(src, dst, **kwargs)

        with patch.object(output.os, "link", side_effect=replace_parent) as linked:
            output.publish(self.stage, self.dest, self.result("sub/tiny"), None)

        self.assertFalse((outside / "tiny").exists())
        self.assertEqual((self.dest / "original" / "tiny").read_bytes(), b"ok")
        self.assertTrue((self.dest / "sub").is_symlink())
        self.assertEqual(linked.call_args.kwargs["follow_symlinks"], False)
        self.assertIsInstance(linked.call_args.kwargs["src_dir_fd"], int)
        self.assertIsInstance(linked.call_args.kwargs["dst_dir_fd"], int)

    def test_publish_rejects_symlink_installed_before_parent_open(self):
        self.write_stage("sub/tiny")
        (self.dest / "sub").mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        real_file_check = output._open_file

        def replace_parent(parent_fd, name, single=False):
            result = real_file_check(parent_fd, name, single=single)
            if name == "tiny" and result is None:
                os.rename(self.dest / "sub", self.dest / "original")
                (self.dest / "sub").symlink_to(outside, target_is_directory=True)
            return result

        with patch.object(output, "_open_file", side_effect=replace_parent):
            with self.assertRaises(ValueError):
                output.publish(self.stage, self.dest, self.result("sub/tiny"), None)
        self.assertFalse((outside / "tiny").exists())

    def test_verify_rejects_malformed_manifest_shapes(self):
        valid = self.manifest_data()
        cases = [
            [],
            {},
            {**valid, "files": {}},
            {**valid, "files": []},
            {**valid, "files": [None]},
            {**valid, "files": [{"path": 1, "size": 2, "sha256": "0" * 64}]},
            {**valid, "files": [{"path": "../tiny", "size": 2, "sha256": "0" * 64}]},
            {**valid, "files": [{"path": "tiny", "size": "2", "sha256": "0" * 64}]},
            {**valid, "files": [{"path": "tiny", "size": True, "sha256": "0" * 64}]},
            {**valid, "files": [{"path": "tiny", "size": -1, "sha256": "0" * 64}]},
            {**valid, "files": [{"path": "tiny", "size": 2, "sha256": 1}]},
            {**valid, "files": [{"path": "tiny", "size": 2, "sha256": "A" * 64}]},
            {**valid, "files": valid["files"] * 2},
            {
                **valid,
                "files": [
                    valid["files"][0],
                    {"path": "tiny/child", "size": 0, "sha256": "0" * 64},
                ],
            },
            {**valid, "app_version": 1},
            {**valid, "sha256": "0" * 64},
            {**valid, "workers": True},
            {**valid, "selection": []},
        ]
        for data in cases:
            with self.subTest(data=data):
                self.assert_invalid_manifest(data)

    def test_verify_rejects_bad_json_and_wrong_manifest_depth(self):
        manifest = self.write_manifest(self.manifest_data())
        manifest.write_text("{")
        with self.assertRaises((ScholarFetchError, ValueError)):
            output.verify(manifest)

        shallow = self.base / "manifest.json"
        shallow.write_text(json.dumps(self.manifest_data()))
        with self.assertRaises((ScholarFetchError, ValueError)):
            output.verify(shallow)

        wrong_layout = self.write_manifest(
            self.manifest_data(), ".scholar-fetch/manifest.json"
        )
        with self.assertRaises((ScholarFetchError, ValueError)):
            output.verify(wrong_layout)

        missing_file = self.write_manifest(self.manifest_data())
        (self.dest / "tiny").unlink()
        with self.assertRaises((ScholarFetchError, ValueError)):
            output.verify(missing_file)
        with self.assertRaises((ScholarFetchError, ValueError)):
            output.verify(self.dest / ".scholar-fetch/absent/manifest.json")

    def test_manifest_schema_version_is_required_and_exact(self):
        valid = self.manifest_data()
        self.assertEqual(output.verify(self.write_manifest(valid))["schema_version"], 1)
        for value in (None, 0, 2, "1", True):
            data = copy.deepcopy(valid)
            if value is None:
                data.pop("schema_version")
            else:
                data["schema_version"] = value
            with self.subTest(value=value):
                self.assert_invalid_manifest(data)

    def test_verify_accepts_generic_external_adapter_manifest(self):
        data = self.manifest_data()
        data.update(
            source="demo",
            workers=1,
            dry_run=False,
            sha256=None,
            selection={"source": "demo"},
        )
        self.assertEqual(
            output.verify(self.write_manifest(data))["files"], data["files"]
        )

    def test_verify_accepts_recursive_gcs_root_object(self):
        (self.dest / "tiny").write_bytes(b"ok")
        crc = base64.b64encode((0).to_bytes(4, "big")).decode()
        data = {
            "schema_version": 1,
            "app_version": scholar_fetch.__version__,
            "source": "gcs",
            "bucket": "sample",
            "object": "",
            "recursive": True,
            "generation": None,
            "include": None,
            "exclude": None,
            "workers": 1,
            "dry_run": False,
            "sha256": None,
            "download_bytes": 2,
            "transfer_seconds": 0.1,
            "selection": {
                "source": "gcs",
                "bucket": "sample",
                "object": "",
                "recursive": True,
                "generation": None,
                "include": None,
                "exclude": None,
            },
            "files": [
                {
                    "object": "tiny",
                    "path": "tiny",
                    "size": 2,
                    "generation": "1",
                    "crc32c": crc,
                    "sha256": sha256(self.dest / "tiny"),
                }
            ],
        }
        self.assertEqual(
            output.verify(self.write_manifest(data))["files"], data["files"]
        )

    def test_transfer_recovers_stage_before_download_and_stamps_manifest(self):
        revision = "a" * 40
        job = {
            "source": "hf",
            "repo": "org/repo",
            "repo_type": "model",
            "files": [],
            "revision": revision,
            "include": None,
            "exclude": None,
            "workers": 1,
            "dry_run": False,
            "sha256": None,
        }
        key = {
            k: v for k, v in job.items() if k not in ("workers", "dry_run", "sha256")
        }
        tag = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:20]
        meta = private(self.dest / ".scholar-fetch", True)
        state = private(meta / tag, True)
        stage = private(state / "partial", True)
        (stage / "tiny").write_bytes(b"ok")
        os.link(stage / "tiny", self.dest / "tiny")

        channel = Mock()

        def download(received_job, received_stage):
            self.assertEqual(received_job, job)
            self.assertFalse((received_stage / "tiny").exists())
            (received_stage / "tiny").write_bytes(b"ok")
            return {
                "commit": revision,
                "hub_version": "test-hub",
                "files": [
                    {
                        "path": "tiny",
                        "size": 2,
                        "git_blob": "b" * 40,
                    }
                ],
            }

        channel.download.side_effect = download
        result = output.transfer(channel, job, self.dest)

        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["app_version"], scholar_fetch.__version__)
        manifest = self.dest / ".scholar-fetch" / tag / "manifest.json"
        saved = json.loads(manifest.read_text())
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual(saved["app_version"], scholar_fetch.__version__)
        output.verify(manifest)
        self.assertEqual((self.dest / "tiny").read_bytes(), b"ok")
        self.assertFalse(stage.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
