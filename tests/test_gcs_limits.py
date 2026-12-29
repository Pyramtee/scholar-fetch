"""Offline checks for bounded GCS planning and the CRC32C fallback."""

import io
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from scholar_fetch import gcs_adapter as gcs

SAMPLE = b"123456789"
JOB = {
    "source": "gcs",
    "bucket": "sample",
    "object": "input/",
    "recursive": True,
    "generation": None,
    "include": None,
    "exclude": None,
    "workers": 1,
    "connections": 0,
    "min_split_size": 8 * 1024 * 1024,
    "range_retries": 3,
    "dry_run": True,
    "sha256": None,
    "max_files": None,
    "max_bytes": None,
}


def item(name, size=9, crc32c="4waSgw=="):
    return {
        "name": name,
        "generation": "123",
        "size": str(size),
        "crc32c": crc32c,
    }


class TestGcsLimits(unittest.TestCase):
    def api(self, page):
        api = gcs.Storage("www.googleapis.com", 10, None)
        api.metadata = Mock(return_value=page)
        api.get = Mock(side_effect=AssertionError("unexpected media request"))
        return api

    def test_max_files_rejects_before_next_page(self):
        api = self.api(
            {
                "nextPageToken": "unused",
                "items": [item("input/a.bin", 1), item("input/b.bin", 2)],
            }
        )
        plan = api.plan({**JOB, "max_files": 1})
        self.assertEqual(next(plan)["path"], "a.bin")
        with self.assertRaisesRegex(ValueError, "max_files=1"):
            next(plan)
        self.assertEqual(api.metadata.call_count, 1)

    def test_max_bytes_rejects_before_next_page(self):
        api = self.api(
            {
                "nextPageToken": "unused",
                "items": [item("input/a.bin", 4), item("input/b.bin", 6)],
            }
        )
        plan = api.plan({**JOB, "max_bytes": 9})
        self.assertEqual(next(plan)["path"], "a.bin")
        with self.assertRaisesRegex(ValueError, "max_bytes=9"):
            next(plan)
        self.assertEqual(api.metadata.call_count, 1)

    def test_limits_apply_after_filtering_and_allow_exact_boundary(self):
        api = self.api(
            {
                "items": [
                    item("input/", 0, "AAAAAA=="),
                    item("input/ignore.txt", 1000),
                    item("input/a.bin", 4),
                    item("input/skip.bin", 1000),
                    item("input/sub/b.bin", 5),
                ]
            }
        )
        files = list(
            api.plan(
                {
                    **JOB,
                    "include": ["*.bin"],
                    "exclude": ["skip*"],
                    "max_files": 2,
                    "max_bytes": 9,
                }
            )
        )
        self.assertEqual([f["path"] for f in files], ["a.bin", "sub/b.bin"])

    def test_fetch_enforces_limit_during_enumeration(self):
        api = self.api(
            {
                "nextPageToken": "unused",
                "items": [item("input/a.bin", 4), item("input/b.bin", 6)],
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "max_bytes=9"):
                gcs.fetch({**JOB, "max_bytes": 9}, api, Path(tmp))
        self.assertEqual(api.metadata.call_count, 1)
        api.get.assert_not_called()

    def test_invalid_limits_are_rejected(self):
        for name in ("max_files", "max_bytes"):
            for value in (0, -1, True, 1.5, "2"):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(ValueError, name):
                        gcs.validate_options({**JOB, name: value})
                    with self.assertRaisesRegex(ValueError, name):
                        list(self.api({"items": []}).plan({**JOB, name: value}))


class TestCrc32cFallback(unittest.TestCase):
    def test_python_crc32c_known_vector_and_streaming(self):
        update = gcs._crc32c_python
        self.assertEqual(
            update(0xFFFFFFFF, SAMPLE, len(SAMPLE)) ^ 0xFFFFFFFF, 0xE3069283
        )
        self.assertEqual(
            update(0xFFFFFFFF, SAMPLE + b"ignored", len(SAMPLE)) ^ 0xFFFFFFFF,
            0xE3069283,
        )
        crc = 0xFFFFFFFF
        for block in (SAMPLE[:4], SAMPLE[4:]):
            crc = update(crc, block, len(block))
        self.assertEqual(crc ^ 0xFFFFFFFF, 0xE3069283)
        self.assertEqual(update(0xFFFFFFFF, b"", 0), 0xFFFFFFFF)

    def test_missing_library_uses_python_fallback(self):
        with patch.object(gcs.ctypes, "CDLL", side_effect=OSError("missing")):
            update = gcs.crc32c_function()
        self.assertIs(update, gcs._crc32c_python)
        self.assertEqual(
            update(0xFFFFFFFF, SAMPLE, len(SAMPLE)) ^ 0xFFFFFFFF, 0xE3069283
        )

    def test_native_fast_path_is_preserved(self):
        native = Mock(return_value=0x1CF96D7C)
        library = SimpleNamespace(ext2fs_crc32c_le=native)
        with patch.object(gcs.ctypes, "CDLL", return_value=library) as load:
            update = gcs.crc32c_function()
        self.assertIs(update, native)
        load.assert_called_once_with("libext2fs.so.2")
        native.assert_called_once_with(0xFFFFFFFF, SAMPLE, len(SAMPLE))
        self.assertEqual(
            native.argtypes,
            (gcs.ctypes.c_uint32, gcs.ctypes.c_char_p, gcs.ctypes.c_size_t),
        )
        self.assertIs(native.restype, gcs.ctypes.c_uint32)

    def test_fetch_works_without_libext2fs(self):
        api = gcs.Storage("www.googleapis.com", 10, None)
        api.metadata = Mock(return_value=item("input/file.bin"))

        @contextmanager
        def get(path, params, offset=None):
            response = io.BytesIO(SAMPLE)
            response.status = 200
            response.getheader = lambda key, default=None: default
            yield response

        api.get = get
        legacy_job = {
            key: value
            for key, value in {
                **JOB,
                "recursive": False,
                "object": "input/file.bin",
                "dry_run": False,
            }.items()
            if key not in ("connections", "min_split_size", "range_retries")
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(gcs.ctypes, "CDLL", side_effect=OSError("missing")),
        ):
            result = gcs.fetch(legacy_job, api, Path(tmp))
            self.assertEqual((Path(tmp) / "file.bin").read_bytes(), SAMPLE)
        self.assertEqual(result["download_bytes"], len(SAMPLE))


if __name__ == "__main__":
    unittest.main(verbosity=2)
