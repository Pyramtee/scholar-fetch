"""Offline progress protocol and GCS callback tests."""

import io
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import gcs_adapter as gcs
from scholar_fetch.sandbox.progress import Progress


class TtyBuffer(io.StringIO):
    def isatty(self):
        return True


def progress_events(stream):
    return [
        json.loads(line[len("PROGRESS ") :]) for line in stream.getvalue().splitlines()
    ]


class ProgressTests(unittest.TestCase):
    def test_disabled_for_non_tty_quiet_and_host_override(self):
        cases = [
            (io.StringIO(), {}),
            (TtyBuffer(), {"quiet": True}),
            (TtyBuffer(), {"progress_tty": False}),
            (io.StringIO(), {"quiet": True, "progress_tty": True}),
        ]
        for stream, job in cases:
            with self.subTest(job=job, tty=stream.isatty()):
                progress = Progress(job, 2, stream)
                progress.advance(1)
                progress.close()
                self.assertEqual(stream.getvalue(), "")

    def test_host_tty_override_allows_sandbox_pipe(self):
        now = [0.0]
        stream = io.StringIO()
        progress = Progress({"progress_tty": True}, 2, stream, clock=lambda: now[0])
        now[0] = 1.0
        progress.advance(2)
        progress.close()
        self.assertEqual(
            progress_events(stream),
            [{"done": 2, "total": 2, "speed": 2.0, "eta": 0.0}],
        )

    def test_speed_and_eta_are_machine_readable(self):
        now = [0.0]
        stream = TtyBuffer()
        progress = Progress({"verbose": False}, 10, stream, clock=lambda: now[0])
        progress.advance(2)
        now[0] = 0.01
        progress.advance(2)  # Throttled, but still included in later events.
        now[0] = 2.0
        progress.advance(2)
        now[0] = 2.01
        progress.advance(1)  # Throttled; close() must flush this update.
        now[0] = 4.0
        progress.close()
        self.assertEqual(
            progress_events(stream),
            [
                {"done": 2, "total": 10, "speed": 0.0, "eta": None},
                {"done": 6, "total": 10, "speed": 3.0, "eta": 1.3},
                {"done": 7, "total": 10, "speed": 1.75, "eta": 1.7},
            ],
        )

    def test_default_stream_is_stderr_and_stdout_stays_clean(self):
        stdout = io.StringIO()
        stderr = TtyBuffer()
        with patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            progress = Progress({"verbose": True}, 1, clock=lambda: 1.0)
            progress.advance(1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(stderr.getvalue().startswith("PROGRESS {"))

    def test_thread_updates_are_serialized(self):
        stream = TtyBuffer()
        ticks = iter(range(1000))
        progress = Progress({}, 200, stream, clock=lambda: next(ticks) * 0.1)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: progress.advance(1), range(200)))
        events = progress_events(stream)
        self.assertEqual([event["done"] for event in events], list(range(1, 201)))
        self.assertEqual(events[-1]["total"], 200)
        self.assertEqual(events[-1]["eta"], 0.0)

    def test_resume_and_total_growth_are_reported_immediately(self):
        now = [0.0]
        stream = TtyBuffer()
        progress = Progress({}, 5, stream, clock=lambda: now[0])
        progress.advance(1)
        progress.resume(2)
        progress.add_total(4)
        now[0] = 1.0
        progress.advance(6)
        self.assertEqual(
            progress_events(stream),
            [
                {"done": 1, "total": 5, "speed": 0.0, "eta": None},
                {"done": 1, "total": 3, "speed": 0.0, "eta": None},
                {"done": 1, "total": 7, "speed": 0.0, "eta": None},
                {"done": 7, "total": 7, "speed": 7.0, "eta": 0.0},
            ],
        )


SAMPLE = b"123456789"
META = {
    "name": "input/file.bin",
    "generation": "123",
    "size": "9",
    "crc32c": "4waSgw==",
}


class GcsProgressTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.item = gcs.record(META, "file.bin")
        self.part = gcs.partial_path(self.root / ".cache" / "gcs", self.item)
        self.part.parent.mkdir(parents=True)

    def api(self, status, body, content_range=None):
        @contextmanager
        def get(path, params, offset=None):
            response = io.BytesIO(body)
            response.status = status
            response.getheader = lambda key, default=None: (
                content_range if key == "Content-Range" else default
            )
            yield response

        return SimpleNamespace(get=get)

    def test_range_loop_reports_each_write(self):
        progress = Mock()
        with patch.object(gcs, "CHUNK", 4):
            count = gcs.download_one(
                self.api(200, SAMPLE),
                "sample",
                self.item,
                self.part,
                gcs._crc32c_python,
                progress,
            )
        self.assertEqual(count, len(SAMPLE))
        self.assertEqual(progress.advance.call_args_list, [call(4), call(4), call(1)])
        self.assertEqual(self.part.read_bytes(), SAMPLE)

    def test_resume_reports_only_new_bytes(self):
        self.part.write_bytes(SAMPLE[:4])
        progress = Mock()
        with patch.object(gcs, "CHUNK", 2):
            count = gcs.download_one(
                self.api(206, SAMPLE[4:], "bytes 4-8/9"),
                "sample",
                self.item,
                self.part,
                gcs._crc32c_python,
                progress,
            )
        self.assertEqual(count, 5)
        self.assertEqual(progress.advance.call_args_list, [call(2), call(2), call(1)])

    def test_ignored_range_expands_total_before_full_transfer(self):
        self.part.write_bytes(SAMPLE[:4])
        progress = Mock()
        count = gcs.download_one(
            self.api(200, SAMPLE),
            "sample",
            self.item,
            self.part,
            gcs._crc32c_python,
            progress,
        )
        self.assertEqual(count, len(SAMPLE))
        progress.add_total.assert_called_once_with(4)
        progress.advance.assert_called_once_with(len(SAMPLE))

    def test_fetch_creates_and_closes_progress(self):
        api = Mock()
        api.plan.return_value = [self.item]
        api.get = self.api(200, SAMPLE).get
        job = {
            "bucket": "sample",
            "workers": 1,
            "dry_run": False,
            "sha256": None,
            "quiet": True,
        }
        with (
            patch.object(gcs, "Progress") as progress_class,
            patch.object(
                gcs.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=10**6),
            ),
        ):
            result = gcs.fetch(job, api, self.root)
        progress_class.assert_called_once_with(job, len(SAMPLE))
        progress_class.return_value.advance.assert_called_once_with(len(SAMPLE))
        progress_class.return_value.close.assert_called_once_with()
        self.assertEqual(result["download_bytes"], len(SAMPLE))
        self.assertGreaterEqual(result["transfer_seconds"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
