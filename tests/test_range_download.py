"""Offline tests for the shared sandbox Range download engine."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.sandbox import range_download
from scholar_fetch.sandbox.range_download import (
    RangeDownloadError,
    RangeUnsupported,
    build_range_plan,
    download_ranges,
)

MIB = 1024 * 1024


def payload(size: int) -> bytes:
    pattern = bytes(range(251))
    return (pattern * ((size + len(pattern) - 1) // len(pattern)))[:size]


def chunks(data: bytes, start: int, end: int, size: int = 65536):
    for offset in range(start, end + 1, size):
        yield data[offset : min(end + 1, offset + size)]


class RangePlanTests(unittest.TestCase):
    def test_module_loads_standalone_like_the_sandbox_adapter_loader(self):
        path = ROOT / "src/scholar_fetch/sandbox/range_download.py"
        spec = importlib.util.spec_from_file_location(
            "_standalone_range_download", path
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.build_range_plan(0, 0, MIB)["ranges"], [])

    def test_explicit_ranges_are_inclusive_and_mib_aligned(self):
        plan = build_range_plan(20 * MIB, 4, MIB)
        self.assertEqual(
            plan,
            {
                "total": 20 * MIB,
                "connections": 4,
                "min_split_size": MIB,
                "range_count": 4,
                "ranges": [
                    {"start": 0, "end": 5 * MIB - 1},
                    {"start": 5 * MIB, "end": 10 * MIB - 1},
                    {"start": 10 * MIB, "end": 15 * MIB - 1},
                    {"start": 15 * MIB, "end": 20 * MIB - 1},
                ],
            },
        )

    def test_auto_thresholds_and_explicit_cap(self):
        cases = [
            (1, 0, 8 * MIB, 1),
            (7 * MIB, 0, 8 * MIB, 1),
            (8 * MIB, 0, 8 * MIB, 1),
            (16 * MIB, 0, 8 * MIB, 2),
            (24 * MIB, 0, 8 * MIB, 3),
            (128 * MIB, 0, 8 * MIB, 16),
            (129 * MIB, 0, 8 * MIB, 16),
            (9 * MIB, 16, 8 * MIB, 1),
            (64 * MIB, 3, 8 * MIB, 3),
            (256 * MIB, 0, MIB, 16),
        ]
        for total, connections, minimum, expected in cases:
            with self.subTest(total=total, connections=connections):
                plan = build_range_plan(total, connections, minimum)
                self.assertEqual(plan["connections"], expected)
                self.assertLessEqual(plan["range_count"], expected)
                self.assertTrue(
                    all(item["start"] <= item["end"] for item in plan["ranges"])
                )

    def test_alignment_may_reduce_the_number_of_ranges(self):
        plan = build_range_plan(17 * MIB, 0, MIB)
        self.assertEqual(plan["connections"], 16)
        self.assertEqual(plan["range_count"], 9)
        self.assertEqual(plan["ranges"][0], {"start": 0, "end": 2 * MIB - 1})
        self.assertEqual(plan["ranges"][-1]["end"], 17 * MIB - 1)

    def test_zero_total_has_an_explicit_empty_range_plan(self):
        self.assertEqual(
            build_range_plan(0, 0, MIB),
            {
                "total": 0,
                "connections": 1,
                "min_split_size": MIB,
                "range_count": 0,
                "ranges": [],
            },
        )

    def test_invalid_planning_arguments(self):
        cases = [
            (-1, 1, MIB),
            (True, 1, MIB),
            (1.5, 1, MIB),
            (1, -1, MIB),
            (1, 17, MIB),
            (1, True, MIB),
            (1, 1.5, MIB),
            (1, 1, 0),
            (1, 1, True),
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                build_range_plan(*arguments)


class RangeDownloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "artifact.bin"
        self.control_path = self.root / "artifact.json"
        self.control_dir = self.root / "artifact"

    def part(self, index: int) -> Path:
        return self.control_dir / f"range-{index:06d}.part"

    def state(self, index: int) -> Path:
        return self.control_dir / f"range-{index:06d}.json"

    def seed_state(self, index, start, end, data, *, digest=None):
        self.control_dir.mkdir(parents=True, exist_ok=True)
        self.state(index).write_text(
            json.dumps(
                {
                    "version": 1,
                    "index": index,
                    "start": start,
                    "end": end,
                    "downloaded": len(data),
                    "sha256": digest or hashlib.sha256(data).hexdigest(),
                    "complete": len(data) == end - start + 1,
                }
            ),
            encoding="utf-8",
        )

    def fetch_data(self, data, calls, size=65536):
        def fetch(start, end):
            calls.append((start, end))
            yield from chunks(data, start, end, size)

        return fetch

    def test_download_assembles_counts_and_cleans_control_files(self):
        data = payload(2 * MIB + 17)
        plan = build_range_plan(len(data), 2, MIB)
        calls = []
        progress = Mock()

        metrics = download_ranges(
            plan,
            self.fetch_data(data, calls),
            self.target,
            self.control_path,
            progress=progress,
            chunk_size=65536,
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(
            metrics,
            {
                "download_bytes": len(data),
                "resumed_bytes": 0,
                "range_count": 2,
                "connections_used": 2,
                "retries": 0,
            },
        )
        self.assertEqual(
            sorted(calls), sorted((r["start"], r["end"]) for r in plan["ranges"])
        )
        self.assertFalse(self.control_dir.exists())
        self.assertEqual(list(self.root.glob(".artifact.bin.*.tmp")), [])
        progress.resume.assert_not_called()
        self.assertEqual(
            sum(item.args[0] for item in progress.advance.call_args_list), len(data)
        )

    def test_ranges_actually_run_concurrently(self):
        data = payload(2 * MIB)
        plan = build_range_plan(len(data), 2, MIB)
        barrier = threading.Barrier(2)

        def fetch(start, end):
            barrier.wait(timeout=2)
            yield from chunks(data, start, end)

        metrics = download_ranges(plan, fetch, self.target, self.control_path)

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["connections_used"], 2)

    def test_bare_partial_resumes_by_size_and_defers_progress_resume(self):
        data = payload(3 * MIB)
        plan = build_range_plan(len(data), 3, MIB)
        prefix = data[MIB : MIB + 123]
        self.control_dir.mkdir()
        self.part(1).write_bytes(prefix)
        calls = []
        progress = Mock()

        metrics = download_ranges(
            plan,
            self.fetch_data(data, calls),
            self.target,
            self.control_path,
            progress=progress,
            chunk_size=65536,
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["download_bytes"], len(data) - len(prefix))
        self.assertEqual(metrics["resumed_bytes"], len(prefix))
        self.assertEqual(metrics["connections_used"], 3)
        self.assertIn((MIB + len(prefix), 2 * MIB - 1), calls)
        self.assertNotIn((MIB, 2 * MIB - 1), calls)
        self.assertEqual(progress.method_calls[0], call.resume(len(prefix)))
        self.assertEqual(progress.resume.call_count, 1)
        self.assertEqual(
            sum(item.args[0] for item in progress.advance.call_args_list),
            len(data) - len(prefix),
        )
        self.assertFalse(self.control_dir.exists())

    def test_changing_connections_reuses_the_persisted_range_layout(self):
        data = payload(2 * MIB)
        original_plan = build_range_plan(len(data), 1, MIB)

        def interrupted(start, end):
            yield data[:100]
            raise OSError("interrupted")

        with self.assertRaises(OSError):
            download_ranges(
                original_plan,
                interrupted,
                self.target,
                self.control_path,
                retries=0,
            )
        saved = json.loads((self.control_dir / "plan.json").read_text())
        self.assertEqual(saved["connections"], 1)
        self.assertEqual(saved["range_count"], 1)

        tuned_plan = build_range_plan(len(data), 2, MIB)
        calls = []
        metrics = download_ranges(
            tuned_plan,
            self.fetch_data(data, calls),
            self.target,
            self.control_path,
            chunk_size=65536,
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(calls, [(100, len(data) - 1)])
        self.assertEqual(metrics["range_count"], 1)
        self.assertEqual(metrics["connections_used"], 1)
        self.assertEqual(metrics["resumed_bytes"], 100)
        self.assertEqual(metrics["download_bytes"], len(data) - 100)

    def test_changed_total_discards_old_partials_and_replans(self):
        old_data = payload(2 * MIB)
        old_plan = build_range_plan(len(old_data), 1, MIB)

        def interrupted(start, end):
            yield old_data[:100]
            raise OSError("interrupted")

        with self.assertRaises(OSError):
            download_ranges(
                old_plan,
                interrupted,
                self.target,
                self.control_path,
                retries=0,
            )

        new_data = payload(4 * MIB)
        new_plan = build_range_plan(len(new_data), 2, MIB)
        calls = []
        metrics = download_ranges(
            new_plan,
            self.fetch_data(new_data, calls),
            self.target,
            self.control_path,
            chunk_size=65536,
        )

        self.assertEqual(self.target.read_bytes(), new_data)
        self.assertEqual(
            sorted(calls),
            [(0, 2 * MIB - 1), (2 * MIB, len(new_data) - 1)],
        )
        self.assertEqual(metrics["range_count"], 2)
        self.assertEqual(metrics["resumed_bytes"], 0)
        self.assertEqual(metrics["download_bytes"], len(new_data))

    def test_complete_bare_partial_is_reused_without_network(self):
        data = payload(MIB)
        plan = build_range_plan(len(data), 1, MIB)
        self.control_dir.mkdir()
        self.part(0).write_bytes(data)
        fetch = Mock(side_effect=AssertionError("complete range must not be fetched"))
        progress = Mock()

        metrics = download_ranges(
            plan, fetch, self.target, self.control_path, progress=progress
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["download_bytes"], 0)
        self.assertEqual(metrics["resumed_bytes"], len(data))
        self.assertEqual(metrics["connections_used"], 0)
        fetch.assert_not_called()
        progress.resume.assert_called_once_with(len(data))
        progress.advance.assert_not_called()
        self.assertFalse(self.control_dir.exists())

    def test_oversize_and_corrupt_parts_are_discarded(self):
        data = payload(2 * MIB)
        plan = build_range_plan(len(data), 2, MIB)
        self.control_dir.mkdir()
        self.part(0).write_bytes(data[:MIB] + b"extra")
        self.part(1).write_bytes(data[MIB:])
        self.seed_state(1, MIB, len(data) - 1, data[MIB:], digest="0" * 64)
        calls = []
        progress = Mock()

        metrics = download_ranges(
            plan,
            self.fetch_data(data, calls),
            self.target,
            self.control_path,
            progress=progress,
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["resumed_bytes"], 0)
        self.assertEqual(metrics["download_bytes"], len(data))
        self.assertEqual(sorted(calls), [(0, MIB - 1), (MIB, len(data) - 1)])
        progress.resume.assert_not_called()

    def test_malformed_range_control_discards_the_untrusted_partial(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        self.control_dir.mkdir()
        self.part(0).write_bytes(data[:100])
        self.state(0).write_text("{not json", encoding="utf-8")
        calls = []

        metrics = download_ranges(
            plan,
            self.fetch_data(data, calls),
            self.target,
            self.control_path,
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["resumed_bytes"], 0)
        self.assertEqual(calls, [(0, len(data) - 1)])

    def test_transient_failure_retries_from_the_partial_size(self):
        data = payload(MIB)
        plan = build_range_plan(len(data), 1, MIB)
        calls = []

        def fetch(start, end):
            calls.append((start, end))
            if len(calls) == 1:
                yield data[:100]
                raise OSError("temporary disconnect")
            yield from chunks(data, start, end)

        with patch.object(range_download.time, "sleep") as sleep:
            metrics = download_ranges(
                plan,
                fetch,
                self.target,
                self.control_path,
                retries=1,
                chunk_size=65536,
            )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["download_bytes"], len(data))
        self.assertEqual(metrics["retries"], 1)
        self.assertEqual(calls, [(0, MIB - 1), (100, MIB - 1)])
        sleep.assert_called_once_with(0.05)

    def test_short_response_retries_the_missing_suffix(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        calls = []

        def fetch(start, end):
            calls.append((start, end))
            if len(calls) == 1:
                yield data[:37]
                return
            yield from chunks(data, start, end)

        with patch.object(range_download.time, "sleep"):
            metrics = download_ranges(
                plan, fetch, self.target, self.control_path, retries=1
            )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(calls, [(0, 1023), (37, 1023)])
        self.assertEqual(metrics["retries"], 1)

    def test_exhausted_retries_keep_partial_and_use_bounded_backoff(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        calls = []

        def fetch(start, end):
            calls.append((start, end))
            yield data[start : start + 10]
            raise ConnectionError("offline")

        with patch.object(range_download.time, "sleep") as sleep:
            with self.assertRaises(ConnectionError):
                download_ranges(
                    plan,
                    fetch,
                    self.target,
                    self.control_path,
                    retries=3,
                    chunk_size=10,
                )

        self.assertEqual(calls, [(0, 1023), (10, 1023), (20, 1023), (30, 1023)])
        self.assertEqual(sleep.call_args_list, [call(0.05), call(0.1), call(0.2)])
        self.assertEqual(self.part(0).read_bytes(), data[:40])
        self.assertFalse(self.target.exists())
        self.assertTrue((self.control_dir / "plan.json").is_file())

    def test_unsupported_before_transfer_uses_single_stream_fallback(self):
        data = payload(2 * MIB)
        plan = build_range_plan(len(data), 2, MIB)
        self.control_dir.mkdir()
        self.part(0).write_bytes(data[:10])
        progress = Mock()

        def fetch(start, end):
            raise RangeUnsupported("server ignored Range")

        def fallback(received_progress):
            self.assertIs(received_progress, progress)
            self.assertFalse(self.control_dir.exists())
            self.target.write_bytes(data)
            progress.advance(len(data))
            return len(data)

        metrics = download_ranges(
            plan,
            fetch,
            self.target,
            self.control_path,
            progress=progress,
            fallback=fallback,
        )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(
            metrics,
            {
                "download_bytes": len(data),
                "resumed_bytes": 0,
                "range_count": 2,
                "connections_used": 1,
                "retries": 0,
            },
        )
        progress.resume.assert_not_called()
        progress.advance.assert_called_once_with(len(data))
        self.assertFalse(self.control_dir.exists())

    def test_unsupported_without_callback_raises_and_keeps_controls(self):
        plan = build_range_plan(1024, 1, MIB)
        self.control_dir.mkdir()
        self.part(0).write_bytes(b"partial")

        def fetch(start, end):
            raise RangeUnsupported("200 response")

        with self.assertRaisesRegex(RangeUnsupported, "200 response"):
            download_ranges(plan, fetch, self.target, self.control_path)

        self.assertEqual(self.part(0).read_bytes(), b"partial")
        self.assertTrue((self.control_dir / "plan.json").is_file())
        self.assertFalse(self.target.exists())

    def test_unsupported_after_transfer_never_falls_back(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        fallback = Mock()

        def fetch(start, end):
            yield data[:10]
            raise RangeUnsupported("Range stopped mid-response")

        with self.assertRaises(RangeUnsupported):
            download_ranges(
                plan,
                fetch,
                self.target,
                self.control_path,
                fallback=fallback,
            )

        fallback.assert_not_called()
        self.assertEqual(self.part(0).read_bytes(), data[:10])
        self.assertFalse(self.target.exists())

    def test_oversize_response_is_rejected_without_writing_the_extra_bytes(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)

        def fetch(start, end):
            yield data[:100]
            yield data[100:] + b"extra"

        with self.assertRaises(RangeDownloadError):
            download_ranges(plan, fetch, self.target, self.control_path, retries=0)

        self.assertEqual(self.part(0).read_bytes(), data[:100])
        self.assertFalse(self.target.exists())

    def test_atomic_assembly_failure_preserves_target_and_resume_parts(self):
        data = payload(MIB)
        plan = build_range_plan(len(data), 1, MIB)
        self.target.write_bytes(b"old target")
        self.control_dir.mkdir()
        self.part(0).write_bytes(data)
        self.seed_state(0, 0, len(data) - 1, data)
        fetch = Mock(side_effect=AssertionError("complete range must not be fetched"))
        real_replace = os.replace

        def fail_target_replace(source, destination):
            if Path(destination) == self.target:
                raise OSError("assembly replace failed")
            return real_replace(source, destination)

        with patch.object(
            range_download.os, "replace", side_effect=fail_target_replace
        ):
            with self.assertRaisesRegex(OSError, "assembly replace failed"):
                download_ranges(plan, fetch, self.target, self.control_path)

        self.assertEqual(self.target.read_bytes(), b"old target")
        self.assertEqual(self.part(0).read_bytes(), data)
        self.assertTrue((self.control_dir / "plan.json").is_file())
        self.assertEqual(list(self.root.glob(".artifact.bin.*.tmp")), [])

        metrics = download_ranges(plan, fetch, self.target, self.control_path)
        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(metrics["download_bytes"], 0)
        self.assertFalse(self.control_dir.exists())

    def test_progress_advances_once_per_nonempty_chunk(self):
        data = payload(100)
        plan = build_range_plan(len(data), 1, MIB)
        progress = Mock()

        def fetch(start, end):
            yield data[:3]
            yield b""
            yield data[3:8]
            yield data[8:]

        download_ranges(plan, fetch, self.target, self.control_path, progress=progress)

        self.assertEqual(
            progress.method_calls, [call.advance(3), call.advance(5), call.advance(92)]
        )
        self.assertEqual(self.target.read_bytes(), data)

    def test_fetch_context_manager_is_supported_and_closed(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        closed = []

        @contextmanager
        def fetch(start, end):
            try:
                yield chunks(data, start, end)
            finally:
                closed.append(True)

        download_ranges(plan, fetch, self.target, self.control_path)

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(closed, [True])

    def test_verify_runs_after_assembly_and_before_cleanup(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        verified = []

        def verify(path):
            self.assertEqual(path, self.target)
            self.assertEqual(path.read_bytes(), data)
            self.assertTrue(self.part(0).is_file())
            self.assertTrue((self.control_dir / "plan.json").is_file())
            verified.append(path)

        download_ranges(
            plan,
            self.fetch_data(data, []),
            self.target,
            self.control_path,
            verify=verify,
        )

        self.assertEqual(verified, [self.target])
        self.assertFalse(self.control_dir.exists())

    def test_verify_failure_keeps_target_and_parts_for_retry(self):
        data = payload(1024)
        plan = build_range_plan(len(data), 1, MIB)
        self.control_dir.mkdir()
        self.part(0).write_bytes(data)
        self.seed_state(0, 0, len(data) - 1, data)
        fetch = Mock(side_effect=AssertionError("complete range must not be fetched"))

        def failed_verify(path):
            self.assertEqual(path.read_bytes(), data)
            raise ValueError("checksum mismatch")

        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            download_ranges(
                plan,
                fetch,
                self.target,
                self.control_path,
                verify=failed_verify,
            )

        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(self.part(0).read_bytes(), data)
        self.assertTrue((self.control_dir / "plan.json").is_file())

        verify = Mock()
        metrics = download_ranges(
            plan,
            fetch,
            self.target,
            self.control_path,
            verify=verify,
        )
        verify.assert_called_once_with(self.target)
        self.assertEqual(metrics["download_bytes"], 0)
        self.assertEqual(metrics["resumed_bytes"], len(data))
        self.assertFalse(self.control_dir.exists())

    def test_zero_byte_plan_creates_empty_target_without_network(self):
        plan = build_range_plan(0, 0, MIB)
        self.target.write_bytes(b"stale")
        fetch = Mock(side_effect=AssertionError("zero-byte plan must not fetch"))
        progress = Mock()

        metrics = download_ranges(
            plan, fetch, self.target, self.control_path, progress=progress
        )

        self.assertEqual(self.target.read_bytes(), b"")
        self.assertEqual(
            metrics,
            {
                "download_bytes": 0,
                "resumed_bytes": 0,
                "range_count": 0,
                "connections_used": 0,
                "retries": 0,
            },
        )
        fetch.assert_not_called()
        progress.resume.assert_not_called()
        progress.advance.assert_not_called()
        self.assertFalse(self.control_dir.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
