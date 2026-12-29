"""Offline tests for cache accounting and conservative state cleanup."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import runtime, state
from scholar_fetch.errors import ChecksumMismatch


class StateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.cache = self.base / "cache"
        self.cache.mkdir(mode=0o700)
        self.config = {"cache_dir": self.cache, "output_dirs": []}

    def make_output(self, name="output"):
        root = self.base / name
        root.mkdir(mode=0o700)
        meta = root / ".scholar-fetch"
        meta.mkdir(mode=0o700)
        return root

    def make_task(self, root, name="task"):
        task = root / ".scholar-fetch" / name
        task.mkdir(mode=0o700)
        return task

    def manifest_data(self, root, content=b"ok", relative="data.bin", **extra):
        published = root / relative
        published.parent.mkdir(parents=True, exist_ok=True)
        published.write_bytes(content)
        data = {
            "schema_version": 1,
            "app_version": "test",
            "files": [
                {
                    "path": relative,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            ],
        }
        data.update(extra)
        return data

    def write_manifest(self, task, data):
        manifest = task / "manifest.json"
        manifest.write_text(json.dumps(data), encoding="utf-8")
        return manifest

    def write_journal(self, task, root, data, journal_state="committed"):
        published = root / data["files"][0]["path"]
        info = published.stat()
        journal = {
            "schema_version": 1,
            "state": journal_state,
            "state_dir": str(task),
            "dest": str(root),
            "stage": str(task / "partial"),
            "atomic": False,
            "files": [
                {
                    "path": data["files"][0]["path"],
                    "size": data["files"][0]["size"],
                    "sha256": data["files"][0]["sha256"],
                    "dev": info.st_dev,
                    "ino": info.st_ino,
                }
            ],
            "manifest_data": copy.deepcopy(data),
        }
        path = task / "publish-journal.json"
        path.write_text(json.dumps(journal), encoding="utf-8")
        return path

    def make_runtime(self, lock_hash, content):
        version = self.cache / "runtimes" / "hf" / lock_hash
        version.mkdir(mode=0o700, parents=True)
        (version / "venv").mkdir(mode=0o700)
        (version / "venv" / "payload").write_bytes(content)
        return version

    def test_cache_info_counts_packages_runtimes_and_output_metadata(self):
        artifact = self.cache / ("a" * 64)
        artifact.write_bytes(b"art")
        temporary = self.cache / ("." + "a" * 64 + ".abcdefgh.tmp")
        temporary.write_bytes(b"temp")
        current_hash = runtime._load_lock().sha256
        current = self.make_runtime(current_hash, b"current")
        old = self.make_runtime("b" * 64, b"old-runtime")

        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        manifest = self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        (partial / "piece").write_bytes(b"p")
        secret = self.base / "credential"
        secret.write_text("TOPSECRET", encoding="utf-8")
        (output / ".scholar-fetch" / "credential-link").symlink_to(secret)
        self.config["output_dirs"] = [output]
        self.config["credential_file"] = secret

        result = state.cache_info(self.config)

        self.assertEqual(result["package_cache"]["bytes"], 7)
        self.assertEqual(result["package_cache"]["files"], 2)
        self.assertEqual(result["package_cache"]["temporary"]["bytes"], 4)
        self.assertEqual(result["package_cache"]["temporary"]["files"], 1)
        self.assertEqual(result["hf_runtime"]["bytes"], len(b"currentold-runtime"))
        self.assertEqual(result["hf_runtime"]["files"], 2)
        self.assertEqual(result["hf_runtime"]["current"]["path"], str(current))
        self.assertEqual(
            {item["lock_sha256"] for item in result["hf_runtime"]["versions"]},
            {current_hash, "b" * 64},
        )
        metadata_bytes = manifest.stat().st_size + 1
        self.assertEqual(result["outputs"][0]["bytes"], metadata_bytes)
        self.assertEqual(result["outputs"][0]["files"], 2)
        self.assertEqual(result["outputs"][0]["symlinks"], 1)
        self.assertNotIn("TOPSECRET", json.dumps(result))
        self.assertTrue(old.exists())

    def test_cache_prune_dry_run_and_apply_preserve_current_and_published(self):
        temporary = self.cache / ("." + "a" * 64 + ".abcdefgh.tmp")
        temporary.write_bytes(b"temp")
        artifact = self.cache / ("a" * 64)
        artifact.write_bytes(b"artifact")
        current_hash = runtime._load_lock().sha256
        current = self.make_runtime(current_hash, b"current")
        old = self.make_runtime("b" * 64, b"old")

        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        manifest = self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        (partial / "leftover").write_bytes(b"left")
        self.config["output_dirs"] = [output]

        planned = state.cache_prune(self.config)
        self.assertTrue(planned["dry_run"])
        self.assertEqual(
            {item["kind"] for item in planned["candidates"]},
            {"package_temporary", "hf_runtime"},
        )
        self.assertEqual(planned["would_remove"], planned["candidates"])
        self.assertTrue(temporary.exists())
        self.assertTrue(old.exists())

        applied = state.cache_prune(self.config, dry_run=False)
        self.assertFalse(applied["dry_run"])
        self.assertFalse(temporary.exists())
        self.assertFalse(old.exists())
        self.assertTrue(artifact.exists())
        self.assertTrue(current.exists())
        self.assertTrue(manifest.exists())
        self.assertTrue((output / "data.bin").exists())
        self.assertTrue((partial / "leftover").exists())

    def test_cache_prune_only_removes_partial_with_explicit_age_policy(self):
        output = self.make_output()
        task = self.make_task(output, "unfinished")
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        (partial / "piece").write_bytes(b"partial")
        old = 1_600_000_000
        os.utime(partial, (old, old))
        self.config["output_dirs"] = [output]

        no_policy = state.cache_prune(self.config, dry_run=False)
        self.assertEqual(no_policy["candidates"], [])
        self.assertTrue(partial.exists())

        planned = state.cache_prune(self.config, older_than_days=1)
        self.assertEqual([item["kind"] for item in planned["candidates"]], ["partial"])
        self.assertTrue(partial.exists())

        applied = state.cache_prune(self.config, dry_run=False, older_than_days=1)
        self.assertEqual(applied["removed"][0]["kind"], "partial")
        self.assertFalse(partial.exists())
        self.assertTrue(task.exists())

    def test_cache_prune_removes_expired_partial_but_protects_manifest(self):
        output = self.make_output()
        task = self.make_task(output, "completed")
        data = self.manifest_data(output)
        manifest = self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        (partial / "leftover").write_bytes(b"leftover")
        old = 1_600_000_000
        os.utime(partial, (old, old))
        self.config["output_dirs"] = [output]

        planned = state.cache_prune(self.config, older_than_days=1)
        self.assertEqual([item["kind"] for item in planned["candidates"]], ["partial"])
        state.cache_prune(self.config, dry_run=False, older_than_days=1)

        self.assertFalse(partial.exists())
        self.assertTrue(manifest.exists())
        self.assertEqual((output / "data.bin").read_bytes(), b"ok")

    def test_cache_prune_preserves_partial_with_active_journal(self):
        output = self.make_output()
        task = self.make_task(output, "active")
        data = self.manifest_data(output)
        self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        (partial / "piece").write_bytes(b"piece")
        journal = self.write_journal(task, output, data, journal_state="linking")
        old = 1_600_000_000
        os.utime(partial, (old, old))
        self.config["output_dirs"] = [output]

        planned = state.cache_prune(self.config, older_than_days=1)
        self.assertEqual(planned["candidates"], [])
        state.cache_prune(self.config, dry_run=False, older_than_days=1)

        self.assertTrue(partial.exists())
        self.assertTrue(journal.exists())
        self.assertTrue((task / "manifest.json").exists())

    def test_cache_prune_revalidates_journal_before_removing_partial(self):
        output = self.make_output()
        task = self.make_task(output, "racing")
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        (partial / "piece").write_bytes(b"piece")
        old = 1_600_000_000
        os.utime(partial, (old, old))
        self.config["output_dirs"] = [output]
        original = state._directory_candidate

        def add_journal(*args, **kwargs):
            self.write_journal(task, output, self.manifest_data(output))
            return original(*args, **kwargs)

        with mock.patch.object(state, "_directory_candidate", side_effect=add_journal):
            with self.assertRaises(ValueError):
                state.cache_prune(self.config, dry_run=False, older_than_days=1)

        self.assertTrue(partial.exists())
        self.assertTrue((task / "publish-journal.json").exists())

    def test_cache_prune_rejects_special_temporary(self):
        temporary = self.cache / ("." + "a" * 64 + ".abcdefgh.tmp")
        os.mkfifo(temporary)

        with self.assertRaises(ValueError):
            state.cache_prune(self.config, dry_run=False)

        self.assertTrue(temporary.exists())

    def test_cache_prune_rejects_special_file_inside_partial(self):
        output = self.make_output()
        task = self.make_task(output)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        special = partial / "fifo"
        os.mkfifo(special)
        old = 1_600_000_000
        os.utime(partial, (old, old))
        self.config["output_dirs"] = [output]

        with self.assertRaises(ValueError):
            state.cache_prune(self.config, dry_run=False, older_than_days=1)

        self.assertTrue(special.exists())
        self.assertTrue(partial.exists())

    def test_cache_prune_rejects_symlink_temporary(self):
        outside = self.base / "outside"
        outside.write_bytes(b"keep")
        (self.cache / ("." + "a" * 64 + ".abcdefgh.tmp")).symlink_to(outside)

        with self.assertRaises(ValueError):
            state.cache_prune(self.config, dry_run=False)

        self.assertEqual(outside.read_bytes(), b"keep")

    def test_cache_prune_rejects_symlink_inside_old_runtime(self):
        outside = self.base / "outside"
        outside.write_bytes(b"keep")
        old = self.make_runtime("b" * 64, b"old")
        (old / "venv" / "link").symlink_to(outside)

        with self.assertRaises(ValueError):
            state.cache_prune(self.config, dry_run=False)

        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertTrue(old.exists())

    def test_cache_prune_rejects_symlink_partial(self):
        output = self.make_output()
        task = self.make_task(output)
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep").write_bytes(b"keep")
        (task / "partial").symlink_to(outside, target_is_directory=True)
        self.config["output_dirs"] = [output]

        with self.assertRaises(ValueError):
            state.cache_prune(self.config, dry_run=False, older_than_days=0)

        self.assertEqual((outside / "keep").read_bytes(), b"keep")

    def test_jobs_list_summarizes_hf_and_gcs_manifests(self):
        output = self.make_output()
        hf_task = self.make_task(output, "hf-task")
        hf_data = {
            "source": "hf",
            "revision": "main",
            "commit": "a" * 40,
            "files": [{"path": "one", "size": 2}, {"path": "two", "size": 3}],
        }
        hf_manifest = self.write_manifest(hf_task, hf_data)
        (hf_task / "partial").mkdir(mode=0o700)
        self.write_journal(hf_task, output, self.manifest_data(output))
        os.utime(hf_manifest, (1_700_000_000, 1_700_000_000))

        gcs_task = self.make_task(output, "gcs-task")
        self.write_manifest(
            gcs_task,
            {
                "source": "gcs",
                "generation": "123",
                "files": [{"path": "object", "size": 4}],
            },
        )

        jobs = state.jobs_list(output)
        by_task = {item["task"]: item for item in jobs}
        self.assertEqual(set(by_task), {"hf-task", "gcs-task"})
        hf = by_task["hf-task"]
        self.assertEqual(hf["source"], "hf")
        self.assertEqual(hf["revision"], "main")
        self.assertEqual(hf["commit"], "a" * 40)
        self.assertEqual(hf["files"], 2)
        self.assertEqual(hf["bytes"], 5)
        self.assertEqual(hf["manifest"], str(hf_manifest))
        self.assertEqual(hf["mtime"], 1_700_000_000)
        self.assertTrue(hf["has_journal"])
        self.assertTrue(hf["has_partial"])
        gcs = by_task["gcs-task"]
        self.assertEqual(gcs["source"], "gcs")
        self.assertEqual(gcs["generation"], "123")
        self.assertFalse(gcs["has_journal"])
        self.assertFalse(gcs["has_partial"])

    def test_jobs_list_rejects_symlink_manifest(self):
        output = self.make_output()
        task = self.make_task(output)
        outside = self.base / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        (task / "manifest.json").symlink_to(outside)

        with self.assertRaises(ValueError):
            state.jobs_list(output)

    def test_jobs_clean_dry_run_and_apply_remove_empty_partial_and_stale_journal(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        manifest = self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        journal = self.write_journal(task, output, data)

        planned = state.jobs_clean(output)
        self.assertTrue(planned["dry_run"])
        self.assertEqual(
            [item["kind"] for item in planned["candidates"]],
            ["partial", "journal"],
        )
        self.assertTrue(partial.exists())
        self.assertTrue(journal.exists())

        applied = state.jobs_clean(output, dry_run=False)
        self.assertEqual(len(applied["removed"]), 2)
        self.assertFalse(partial.exists())
        self.assertFalse(journal.exists())
        self.assertTrue(manifest.exists())
        self.assertTrue((output / "data.bin").exists())

    def test_jobs_clean_dry_run_does_not_write(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        manifest = self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        journal = self.write_journal(task, output, data)
        before = {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (manifest, journal, output / "data.bin")
        }

        with (
            mock.patch.object(state.shutil, "rmtree") as rmtree,
            mock.patch.object(Path, "unlink", autospec=True) as unlink,
        ):
            result = state.jobs_clean(output)

        self.assertTrue(result["dry_run"])
        self.assertEqual(result["removed"], [])
        rmtree.assert_not_called()
        unlink.assert_not_called()
        self.assertEqual(
            before,
            {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before},
        )
        self.assertTrue(partial.exists())

    def test_jobs_clean_revalidates_journal_before_removing_partial(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        original = state._directory_candidate

        def add_active_journal(*args, **kwargs):
            self.write_journal(task, output, data, journal_state="linking")
            return original(*args, **kwargs)

        with mock.patch.object(
            state, "_directory_candidate", side_effect=add_active_journal
        ):
            with self.assertRaises(ValueError):
                state.jobs_clean(output, dry_run=False)

        self.assertTrue(partial.exists())
        self.assertTrue((task / "publish-journal.json").exists())
        self.assertTrue((task / "manifest.json").exists())

    def test_jobs_clean_rejects_special_journal(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        self.write_manifest(task, data)
        journal = task / "publish-journal.json"
        os.mkfifo(journal)

        with self.assertRaises(ValueError):
            state.jobs_clean(output, dry_run=False)

        self.assertTrue(journal.exists())

    def test_jobs_clean_preserves_nonempty_partial_and_active_journal(self):
        output = self.make_output()
        nonempty = self.make_task(output, "nonempty")
        data = self.manifest_data(output)
        self.write_manifest(nonempty, data)
        partial = nonempty / "partial"
        partial.mkdir(mode=0o700)
        (partial / "piece").write_bytes(b"piece")

        active = self.make_task(output, "active")
        self.write_manifest(active, data)
        (active / "partial").mkdir(mode=0o700)
        journal = self.write_journal(active, output, data, journal_state="linking")

        result = state.jobs_clean(output, dry_run=False)
        self.assertEqual(result["candidates"], [])
        self.assertTrue((partial / "piece").exists())
        self.assertTrue((active / "partial").exists())
        self.assertTrue(journal.exists())

    def test_jobs_clean_verifies_manifest_before_removing_journal(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        journal = self.write_journal(task, output, data)
        (output / "data.bin").write_bytes(b"changed")

        with self.assertRaises(ChecksumMismatch):
            state.jobs_clean(output, dry_run=False)

        self.assertTrue(journal.exists())
        self.assertTrue(partial.exists())

    def test_jobs_clean_rejects_mismatched_terminal_journal(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        manifest = self.write_manifest(task, data)
        partial = task / "partial"
        partial.mkdir(mode=0o700)
        journal = self.write_journal(task, output, data)
        payload = json.loads(journal.read_text(encoding="utf-8"))
        payload["manifest_data"]["app_version"] = "different"
        journal.write_text(json.dumps(payload), encoding="utf-8")

        with self.assertRaises(ValueError):
            state.jobs_clean(output, dry_run=False)

        self.assertTrue(journal.exists())
        self.assertTrue(manifest.exists())
        self.assertTrue(partial.exists())
        self.assertEqual((output / "data.bin").read_bytes(), b"ok")

    def test_jobs_clean_rejects_symlink_journal(self):
        output = self.make_output()
        task = self.make_task(output)
        data = self.manifest_data(output)
        self.write_manifest(task, data)
        outside = self.base / "outside-journal"
        outside.write_text("{}", encoding="utf-8")
        (task / "publish-journal.json").symlink_to(outside)

        with self.assertRaises(ValueError):
            state.jobs_clean(output, dry_run=False)

        self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
