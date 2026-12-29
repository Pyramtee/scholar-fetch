"""Crash recovery and optional rollback for journaled output publication."""

import copy
import errno
import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import output
from scholar_fetch.errors import OutputConflict
from scholar_fetch.packages import sha256


class FakeChannel:
    def __init__(self, files, before_download=None):
        self.files = files
        self.before_download = before_download
        self.work = Path("/unused")
        self.trace = Mock()
        self.download = Mock(side_effect=self._download)

    def _download(self, job, stage):
        if self.before_download is not None:
            self.before_download(stage)
        items = []
        for relative, content in self.files.items():
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            items.append(
                {
                    "path": relative,
                    "size": len(content),
                    "git_blob": "b" * 40,
                }
            )
        revision = job.get("revision") or ""
        commit = revision if len(revision) == 40 else "c" * 40
        return {
            "commit": commit,
            "hub_version": "test-hub",
            "files": items,
        }


class OutputTransactionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.stage = self.base / "stage"
        self.dest = self.base / "dest"
        self.stage.mkdir(mode=0o700)
        self.dest.mkdir(mode=0o700)
        self.state = self.state_for(self.job())
        self.state.parent.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        self.journal = self.state / "publish-journal.json"
        self.manifest = self.state / "manifest.json"

    def write_stage(self, relative, content):
        path = self.stage / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def result(self, files):
        return {
            "files": [
                {"path": relative, "size": len(content)}
                for relative, content in files.items()
            ]
        }

    def job(self, **updates):
        job = {
            "source": "hf",
            "repo": "org/repo",
            "repo_type": "model",
            "files": [],
            "revision": "main",
            "include": None,
            "exclude": None,
            "workers": 1,
            "dry_run": False,
            "sha256": None,
        }
        job.update(updates)
        return job

    def state_for(self, job):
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
            )
        }
        tag = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:20]
        return self.dest / ".scholar-fetch" / tag

    def interrupt_after_first_link(self, fail_before_second=False):
        real_link = os.link
        calls = 0

        def interrupted(src, dst, **kwargs):
            nonlocal calls
            calls += 1
            if fail_before_second and calls == 2:
                raise OSError(errno.EIO, "injected link failure")
            result = real_link(src, dst, **kwargs)
            if not fail_before_second:
                raise OSError(errno.EIO, "injected post-link crash")
            return result

        return interrupted

    def test_journal_records_transitions_metadata_and_fsyncs(self):
        self.write_stage("nested/tiny", b"transaction")
        result = self.result({"nested/tiny": b"transaction"})
        states = []
        real_write = output._write_journal

        def record(journal, data):
            states.append(copy.deepcopy(data["state"]))
            real_write(journal, data)

        with (
            patch.object(output, "_write_journal", side_effect=record),
            patch.object(output.os, "fsync", wraps=os.fsync) as fsync,
        ):
            output.publish(
                self.stage,
                self.dest,
                result,
                None,
                journal=self.journal,
                atomic=True,
            )

        self.assertEqual(states[0], "prepared")
        self.assertIn("linking", states)
        self.assertIn("linked", states)
        self.assertEqual(states[-1], "complete")
        self.assertGreaterEqual(fsync.call_count, 6)
        data = json.loads(self.journal.read_text())
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["state"], "complete")
        self.assertEqual(data["state_dir"], str(self.state))
        self.assertTrue(data["atomic"])
        entry = data["files"][0]
        target = self.dest / "nested/tiny"
        info = target.stat()
        self.assertEqual(entry["path"], "nested/tiny")
        self.assertEqual(entry["size"], len(b"transaction"))
        self.assertEqual(entry["sha256"], sha256(target))
        self.assertEqual((entry["dev"], entry["ino"]), (info.st_dev, info.st_ino))
        self.assertTrue(entry["created"])
        self.assertEqual(data["manifest_data"]["files"][0]["sha256"], sha256(target))

    def test_recover_after_link_created_target_then_raised(self):
        self.write_stage("one", b"one")
        self.write_stage("two", b"two")
        result = self.result({"one": b"one", "two": b"two"})

        with patch.object(
            output.os, "link", side_effect=self.interrupt_after_first_link()
        ):
            with self.assertRaises(OSError):
                output.publish(
                    self.stage, self.dest, result, None, journal=self.journal
                )

        self.assertEqual((self.dest / "one").read_bytes(), b"one")
        self.assertFalse((self.dest / "two").exists())
        self.assertEqual(json.loads(self.journal.read_text())["state"], "linking")

        self.assertTrue(output.recover_publication(self.state, self.dest))

        self.assertEqual((self.dest / "one").read_bytes(), b"one")
        self.assertEqual((self.dest / "two").read_bytes(), b"two")
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.stage / "one").exists())
        self.assertFalse((self.stage / "two").exists())
        output.verify(self.manifest)

    def test_recover_after_second_link_failed_before_creation(self):
        self.write_stage("one", b"one")
        self.write_stage("two", b"two")
        result = self.result({"one": b"one", "two": b"two"})

        with patch.object(
            output.os,
            "link",
            side_effect=self.interrupt_after_first_link(fail_before_second=True),
        ):
            with self.assertRaises(OSError):
                output.publish(
                    self.stage, self.dest, result, None, journal=self.journal
                )

        self.assertTrue((self.dest / "one").exists())
        self.assertFalse((self.dest / "two").exists())
        output.recover_publication(self.state, self.dest)
        self.assertEqual((self.dest / "two").read_bytes(), b"two")
        output.verify(self.manifest)

    def test_non_atomic_manifest_failure_is_recoverable(self):
        files = {"one": b"one", "two": b"two"}
        channel = FakeChannel(files)
        job = self.job()
        state = self.state_for(job)
        journal = state / "publish-journal.json"
        real_write_text = Path.write_text

        def fail_manifest(path, *args, **kwargs):
            if path.name == "manifest.tmp":
                raise OSError(errno.ENOSPC, "injected full disk")
            return real_write_text(path, *args, **kwargs)

        with patch.object(Path, "write_text", new=fail_manifest):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        self.assertEqual((self.dest / "one").read_bytes(), b"one")
        self.assertEqual((self.dest / "two").read_bytes(), b"two")
        self.assertFalse((state / "manifest.json").exists())
        self.assertEqual(json.loads(journal.read_text())["state"], "manifest")

        output.recover_publication(state, self.dest)

        output.verify(state / "manifest.json")
        self.assertFalse(journal.exists())

    def test_atomic_rollback_removes_created_and_preserves_preexisting(self):
        files = {"existing": b"same", "one": b"one", "two": b"two"}
        existing = self.dest / "existing"
        existing.write_bytes(b"same")
        existing_inode = existing.stat().st_ino
        unrelated = self.dest / "unrelated"
        unrelated.write_bytes(b"keep")
        unrelated_inode = unrelated.stat().st_ino
        channel = FakeChannel(files)
        job = self.job(atomic=True)
        state = self.state_for(job)
        real_link = os.link

        def fail_second(src, dst, **kwargs):
            if dst == "two":
                raise OSError(errno.EIO, "injected link failure")
            return real_link(src, dst, **kwargs)

        with patch.object(output.os, "link", side_effect=fail_second):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        self.assertEqual(existing.read_bytes(), b"same")
        self.assertEqual(existing.stat().st_ino, existing_inode)
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.assertEqual(unrelated.stat().st_ino, unrelated_inode)
        self.assertFalse((self.dest / "one").exists())
        self.assertFalse((self.dest / "two").exists())
        self.assertFalse((state / "publish-journal.json").exists())
        self.assertFalse((state / "manifest.json").exists())

    def test_atomic_rollback_after_post_link_exception(self):
        channel = FakeChannel({"tiny": b"tiny"})
        job = self.job(atomic=True)
        state = self.state_for(job)

        with patch.object(
            output.os, "link", side_effect=self.interrupt_after_first_link()
        ):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        self.assertFalse((self.dest / "tiny").exists())
        self.assertFalse((state / "publish-journal.json").exists())
        self.assertEqual((state / "partial" / "tiny").read_bytes(), b"tiny")

    def test_non_atomic_link_failure_keeps_partial_publication(self):
        files = {"one": b"one", "two": b"two"}
        channel = FakeChannel(files)
        job = self.job()
        state = self.state_for(job)

        with patch.object(
            output.os,
            "link",
            side_effect=self.interrupt_after_first_link(fail_before_second=True),
        ):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        self.assertEqual((self.dest / "one").read_bytes(), b"one")
        self.assertFalse((self.dest / "two").exists())
        self.assertTrue((state / "publish-journal.json").exists())
        self.assertFalse((state / "manifest.json").exists())

        output.recover_publication(state, self.dest)
        self.assertEqual((self.dest / "two").read_bytes(), b"two")
        output.verify(state / "manifest.json")

    def test_rollback_refuses_to_delete_inode_mismatch(self):
        self.write_stage("tiny", b"same")
        output.publish(
            self.stage,
            self.dest,
            self.result({"tiny": b"same"}),
            None,
            journal=self.journal,
        )
        target = self.dest / "tiny"
        replacement = self.base / "replacement"
        replacement.write_bytes(b"same")
        os.replace(replacement, target)

        with self.assertRaises(OutputConflict):
            output.rollback_publication(self.journal, self.dest)

        self.assertEqual(target.read_bytes(), b"same")
        self.assertTrue(self.journal.exists())

    def test_rollback_keeps_file_not_confirmed_created(self):
        self.write_stage("tiny", b"same")
        output.publish(
            self.stage,
            self.dest,
            self.result({"tiny": b"same"}),
            None,
            journal=self.journal,
        )
        data = json.loads(self.journal.read_text())
        data["state"] = "prepared"
        data.pop("current", None)
        data["files"][0]["created"] = False
        self.journal.write_text(json.dumps(data))
        os.link(self.dest / "tiny", self.stage / "tiny")

        output.rollback_publication(self.journal, self.dest)

        self.assertEqual((self.dest / "tiny").read_bytes(), b"same")
        self.assertFalse(self.journal.exists())

    def test_recovery_accepts_restored_source_inode_recorded_in_journal(self):
        self.write_stage("tiny", b"same")
        (self.dest / "tiny").write_bytes(b"same")
        output.publish(
            self.stage,
            self.dest,
            self.result({"tiny": b"same"}),
            None,
            journal=self.journal,
        )
        data = json.loads(self.journal.read_text())
        self.assertTrue(data["files"][0]["existed"])
        self.assertNotEqual(
            (data["files"][0]["dev"], data["files"][0]["ino"]),
            (data["files"][0]["source_dev"], data["files"][0]["source_ino"]),
        )
        (self.dest / "tiny").unlink()
        os.link(self.stage / "tiny", self.dest / "tiny")

        output.recover_publication(self.state, self.dest)

        self.assertEqual((self.dest / "tiny").read_bytes(), b"same")
        output.verify(self.manifest)
        self.assertFalse(self.journal.exists())

    def test_recovery_conflict_preserves_target_and_journal(self):
        self.write_stage("tiny", b"original")
        with patch.object(
            output.os, "link", side_effect=self.interrupt_after_first_link()
        ):
            with self.assertRaises(OSError):
                output.publish(
                    self.stage,
                    self.dest,
                    self.result({"tiny": b"original"}),
                    None,
                    journal=self.journal,
                )
        target = self.dest / "tiny"
        replacement = self.base / "replacement"
        replacement.write_bytes(b"changed")
        os.replace(replacement, target)

        with self.assertRaises(OutputConflict):
            output.recover_publication(self.state, self.dest)

        self.assertEqual(target.read_bytes(), b"changed")
        self.assertTrue(self.journal.exists())
        self.assertFalse(self.manifest.exists())
        self.assertEqual((self.stage / "tiny").read_bytes(), b"original")

    def test_recovery_after_manifest_replace_does_not_rewrite_commit(self):
        channel = FakeChannel({"tiny": b"tiny"})
        job = self.job()
        state = self.state_for(job)
        real_write_json = output._write_json_file

        def fail_after_manifest(path, data, temporary=None):
            real_write_json(path, data, temporary)
            if Path(path) == state / "manifest.json":
                raise OSError(errno.EIO, "injected post-replace crash")

        with patch.object(output, "_write_json_file", side_effect=fail_after_manifest):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        journal = state / "publish-journal.json"
        self.assertEqual(json.loads(journal.read_text())["state"], "manifest")
        self.assertTrue((state / "manifest.json").exists())

        with patch.object(
            output,
            "_write_json_file",
            side_effect=AssertionError("committed manifest was rewritten"),
        ):
            self.assertTrue(output.recover_publication(state, self.dest))

        self.assertFalse(journal.exists())
        output.verify(state / "manifest.json")

    def test_committed_recovery_rejects_manifest_mismatch(self):
        channel = FakeChannel({"tiny": b"tiny"})
        job = self.job()
        state = self.state_for(job)
        real_write_journal = output._write_journal

        def crash_after_commit(journal, data):
            real_write_journal(journal, data)
            if data["state"] == "committed":
                raise OSError(errno.EIO, "injected post-commit crash")

        with patch.object(output, "_write_journal", side_effect=crash_after_commit):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        journal = state / "publish-journal.json"
        manifest = state / "manifest.json"
        changed = json.loads(manifest.read_text())
        changed["app_version"] = "different-version"
        manifest.write_text(json.dumps(changed))

        with self.assertRaises(OutputConflict):
            output.recover_publication(state, self.dest)

        self.assertTrue(journal.exists())
        self.assertEqual(json.loads(manifest.read_text()), changed)
        self.assertEqual((self.dest / "tiny").read_bytes(), b"tiny")

    def test_runtime_tuning_is_excluded_from_task_key_and_reuses_manifest(self):
        files = {"tiny": b"tiny"}
        channel = FakeChannel(files)
        job = self.job(
            revision="a" * 40,
            connections=4,
            min_split_size=1024,
            range_retries=2,
        )

        def journal_exists(stage):
            self.assertTrue((self.state_for(job) / "publish-journal.json").exists())

        channel.before_download = journal_exists
        first = output.transfer(channel, job, self.dest)
        state = self.state_for(job)
        self.assertEqual(first["manifest"], str(state / "manifest.json"))
        self.assertFalse((state / "publish-journal.json").exists())

        second = output.transfer(
            channel,
            {
                **job,
                "atomic": True,
                "connections": 8,
                "min_split_size": 4096,
                "range_retries": 0,
            },
            self.dest,
        )

        self.assertTrue(second["reused"])
        self.assertEqual(second["manifest"], str(state / "manifest.json"))
        self.assertEqual(second["download_bytes"], 0)
        self.assertEqual(second["transfer_seconds"], 0)
        self.assertEqual(channel.download.call_count, 1)
        self.assertFalse((state / "publish-journal.json").exists())

    def test_transfer_recovers_publication_before_download(self):
        self.write_stage("tiny", b"tiny")
        with patch.object(
            output.os, "link", side_effect=self.interrupt_after_first_link()
        ):
            with self.assertRaises(OSError):
                output.publish(
                    self.stage,
                    self.dest,
                    self.result({"tiny": b"tiny"}),
                    None,
                    journal=self.journal,
                )
        (self.dest / "tiny").unlink()
        job = self.job()
        state = self.state_for(job)
        self.assertEqual(state, self.state)

        def recovered(stage):
            self.assertEqual((self.dest / "tiny").read_bytes(), b"tiny")
            self.assertTrue((state / "publish-journal.json").exists())

        channel = FakeChannel({"tiny": b"tiny"}, before_download=recovered)
        output.transfer(channel, job, self.dest)

        self.assertEqual((self.dest / "tiny").read_bytes(), b"tiny")
        output.verify(state / "manifest.json")

    def test_manifest_replace_failure_rolls_back_atomic_publication(self):
        channel = FakeChannel({"tiny": b"tiny"})
        job = self.job(atomic=True)
        state = self.state_for(job)
        real_replace = os.replace

        def fail_manifest(src, dst):
            if Path(dst) == state / "manifest.json":
                raise OSError(errno.EIO, "injected replace failure")
            return real_replace(src, dst)

        with patch.object(output.os, "replace", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        self.assertFalse((self.dest / "tiny").exists())
        self.assertFalse((state / "manifest.json").exists())
        self.assertFalse((state / "publish-journal.json").exists())

    def test_manifest_fsync_failure_after_replace_preserves_commit(self):
        channel = FakeChannel({"tiny": b"tiny"})
        job = self.job(atomic=True)
        state = self.state_for(job)
        real_fsync = os.fsync
        failed = False

        def fail_once(fd):
            nonlocal failed
            info = os.fstat(fd)
            if (
                not failed
                and stat.S_ISDIR(info.st_mode)
                and info.st_ino == state.stat().st_ino
                and (state / "manifest.json").exists()
            ):
                failed = True
                raise OSError(errno.EIO, "injected directory fsync failure")
            return real_fsync(fd)

        with patch.object(output.os, "fsync", side_effect=fail_once):
            with self.assertRaises(OSError):
                output.transfer(channel, job, self.dest)

        self.assertTrue(failed)
        self.assertEqual((self.dest / "tiny").read_bytes(), b"tiny")
        output.verify(state / "manifest.json")
        self.assertFalse((state / "publish-journal.json").exists())

    def test_journal_io_failure_creates_no_target(self):
        self.write_stage("tiny", b"tiny")
        with patch.object(
            output, "_write_journal", side_effect=OSError(errno.ENOSPC, "full")
        ):
            with self.assertRaises(OSError):
                output.publish(
                    self.stage,
                    self.dest,
                    self.result({"tiny": b"tiny"}),
                    None,
                    journal=self.journal,
                    atomic=True,
                )

        self.assertFalse((self.dest / "tiny").exists())
        self.assertFalse(self.journal.exists())


@pytest.mark.parametrize(
    "crash_state",
    [
        "downloading",
        "prepared",
        "linking",
        "linked",
        "complete",
        "manifest",
        "committed",
    ],
)
def test_recover_publication_at_each_journal_state(tmp_path: Path, crash_state: str):
    dest = tmp_path / "dest"
    dest.mkdir(mode=0o700)
    unrelated = dest / "unrelated"
    unrelated.write_bytes(b"keep")
    unrelated_inode = unrelated.stat().st_ino
    job: dict[str, object] = {
        "source": "hf",
        "repo": "org/repo",
        "repo_type": "model",
        "files": [],
        "revision": "main",
        "include": None,
        "exclude": None,
        "workers": 1,
        "dry_run": False,
        "sha256": None,
    }
    key = {
        key: value
        for key, value in job.items()
        if key
        not in (
            "workers",
            "connections",
            "min_split_size",
            "range_retries",
            "dry_run",
            "sha256",
            "atomic",
        )
    }
    tag = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:20]
    state = dest / ".scholar-fetch" / tag
    journal = state / "publish-journal.json"
    real_write_journal = output._write_journal

    def crash_after_state(path, data):
        real_write_journal(path, data)
        if data["state"] == crash_state:
            raise OSError(errno.EIO, f"injected {crash_state} crash")

    with patch.object(output, "_write_journal", side_effect=crash_after_state):
        with pytest.raises(OSError):
            output.transfer(FakeChannel({"tiny": b"tiny"}), job, dest)

    assert json.loads(journal.read_text())["state"] == crash_state
    if crash_state == "downloading":
        assert output.recover_publication(state, dest) is False
        assert journal.exists()
        output.transfer(FakeChannel({"tiny": b"tiny"}), job, dest)
    else:
        assert output.recover_publication(state, dest) is True

    assert not journal.exists()
    output.verify(state / "manifest.json")
    assert (dest / "tiny").read_bytes() == b"tiny"
    assert unrelated.read_bytes() == b"keep"
    assert unrelated.stat().st_ino == unrelated_inode


@pytest.mark.parametrize(
    ("updates", "field"),
    [
        ({"connections": -1}, "connections"),
        ({"connections": 17}, "connections"),
        ({"connections": True}, "connections"),
        ({"min_split_size": 0}, "min-split-size"),
        ({"min_split_size": "8388608"}, "min-split-size"),
        ({"range_retries": -1}, "range-retries"),
        ({"range_retries": 11}, "range-retries"),
    ],
)
def test_validate_job_rejects_invalid_range_options(updates, field):
    job = {
        "source": "hf",
        "repo": "org/repo",
        "repo_type": "model",
        "files": [],
        "revision": "main",
        "include": None,
        "exclude": None,
        "workers": 1,
        "dry_run": False,
        "sha256": None,
        **updates,
    }
    with pytest.raises(ValueError, match=field):
        output.validate_job(job)


if __name__ == "__main__":
    unittest.main(verbosity=2)
