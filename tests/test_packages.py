"""Offline tests for package cache handling and browser profile selection."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import packages


class PackageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.cache = self.base / "cache"
        self.cache.mkdir(mode=0o700)
        self.cache.chmod(0o700)
        self.content = b"verified package bytes"
        self.key = hashlib.sha256(self.content).hexdigest()
        self.item = {
            "url": "https://packages.example/scholartool",
            "sha256": self.key,
        }

    def fetch_content(self, _url, stream, config=None, cache_dir=None):
        stream.write(self.content)

    def test_valid_cache_entry_is_reused_without_fetching(self):
        cached = self.cache / self.key
        cached.write_bytes(self.content)
        with patch.object(packages, "fetch") as fetch:
            result = packages.package(self.item, cache_dir=self.cache)
        self.assertEqual(result, cached)
        fetch.assert_not_called()
        self.assertEqual(set(self.cache.iterdir()), {cached})

    def test_download_is_verified_and_published_in_explicit_cache(self):
        ignored = self.base / "ignored"
        with patch.object(packages, "fetch", side_effect=self.fetch_content) as fetch:
            result = packages.package(
                self.item,
                config={"cache_dir": ignored},
                cache_dir=self.cache,
            )
        cached = self.cache / self.key
        self.assertEqual(result, cached)
        self.assertEqual(cached.read_bytes(), self.content)
        self.assertEqual(set(self.cache.iterdir()), {cached})
        self.assertFalse(ignored.exists())
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["cache_dir"], self.cache)

    def test_corrupt_cache_entry_is_replaced(self):
        cached = self.cache / self.key
        cached.write_bytes(b"corrupt")
        with patch.object(packages, "fetch", side_effect=self.fetch_content):
            result = packages.package(self.item, cache_dir=self.cache)
        self.assertEqual(result, cached)
        self.assertEqual(cached.read_bytes(), self.content)
        self.assertEqual(set(self.cache.iterdir()), {cached})

    def test_symlink_cache_entry_is_replaced_without_touching_target(self):
        cached = self.cache / self.key
        outside = self.base / "outside"
        outside.write_bytes(self.content)
        cached.symlink_to(outside)
        with patch.object(packages, "fetch", side_effect=self.fetch_content):
            result = packages.package(self.item, cache_dir=self.cache)
        self.assertEqual(result, cached)
        self.assertFalse(cached.is_symlink())
        self.assertEqual(cached.read_bytes(), self.content)
        self.assertEqual(outside.read_bytes(), self.content)
        self.assertEqual(set(self.cache.iterdir()), {cached})

    def test_digest_mismatch_preserves_cache_and_removes_temp_file(self):
        cached = self.cache / self.key
        cached.write_bytes(b"previous")

        def fetch_wrong(_url, stream, config=None, cache_dir=None):
            stream.write(b"changed")

        with patch.object(packages, "fetch", side_effect=fetch_wrong):
            with self.assertRaisesRegex(ValueError, "SHA-256 已变化"):
                packages.package(self.item, cache_dir=self.cache)
        self.assertEqual(cached.read_bytes(), b"previous")
        self.assertEqual(set(self.cache.iterdir()), {cached})

    def test_fetch_failure_removes_temp_file(self):
        with patch.object(packages, "fetch", side_effect=OSError("offline")):
            with self.assertRaisesRegex(OSError, "offline"):
                packages.package(self.item, cache_dir=self.cache)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_check_returns_remote_digest_without_touching_cache(self):
        cached = self.cache / self.key
        cached.write_bytes(b"cached")
        with patch.object(packages, "fetch", side_effect=self.fetch_content):
            actual = packages.package(self.item, check=True, cache_dir=self.cache)
        self.assertEqual(actual, self.key)
        self.assertEqual(cached.read_bytes(), b"cached")
        self.assertEqual(set(self.cache.iterdir()), {cached})

    def test_invalid_digest_cannot_escape_cache(self):
        escaped = self.base / "escaped"
        with patch.object(packages, "fetch") as fetch:
            with self.assertRaisesRegex(ValueError, "64 位小写十六进制"):
                packages.package(
                    {**self.item, "sha256": "../escaped"}, cache_dir=self.cache
                )
        fetch.assert_not_called()
        self.assertFalse(escaped.exists())

    def test_cache_must_be_a_private_directory(self):
        self.cache.chmod(0o755)
        with patch.object(packages, "fetch") as fetch:
            with self.assertRaisesRegex(ValueError, "0700"):
                packages.package(self.item, cache_dir=self.cache)
        fetch.assert_not_called()

    def test_browser_libs_follow_machine_architecture(self):
        profiles = packages.ROOT / "profiles"
        cases = (
            ("aarch64", "browser-libs-arm64.json"),
            ("x86_64", "browser-libs.json"),
        )
        for machine, filename in cases:
            with self.subTest(machine=machine):
                expected = json.loads((profiles / filename).read_text(encoding="utf-8"))
                with patch.object(packages.platform, "machine", return_value=machine):
                    self.assertEqual(packages.browser_libs(), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
