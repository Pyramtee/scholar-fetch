"""Offline CLI contract tests."""

from __future__ import annotations

import json
import os
import subprocess as sp
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "scholar-fetch"
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.cli import _error_code
from scholar_fetch.errors import ChecksumMismatch, OutputConflict


class CliTests(unittest.TestCase):
    def run_cli(self, *arguments: str) -> sp.CompletedProcess[str]:
        return sp.run(
            [str(APP), *arguments],
            check=False,
            capture_output=True,
            text=True,
        )

    def test_version(self):
        result = self.run_cli("--version")
        self.assertEqual(result.returncode, 0)
        self.assertIn("scholar-fetch 0.2.0", result.stdout)

    def test_module_entry_point(self):
        result = sp.run(
            [sys.executable, "-m", "scholar_fetch", "--version"],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("scholar-fetch 0.2.0", result.stdout)

    def test_campus_list_is_json(self):
        result = self.run_cli("campus", "list", "--json")
        self.assertEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertFalse(data["manual"]["automatic"])
        self.assertTrue(data["fudan"]["automatic"])

    def test_config_init_and_validate(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory) / "site.json"
            created = self.run_cli("--site", str(site), "config", "init", "--json")
            self.assertEqual(created.returncode, 0, created.stderr)
            self.assertTrue(site.is_file())
            validated = self.run_cli(
                "--site", str(site), "config", "validate", "--json"
            )
            self.assertEqual(validated.returncode, 0, validated.stderr)
            self.assertTrue(json.loads(validated.stdout)["valid"])
            duplicate = self.run_cli("--site", str(site), "config", "init", "--json")
            self.assertEqual(duplicate.returncode, 1)
            self.assertEqual(json.loads(duplicate.stdout)["code"], "config_error")

    def test_invalid_job_returns_json_error(self):
        result = self.run_cli(
            "hf",
            "download",
            "owner/repo",
            "--max-workers",
            "0",
            "--json",
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["code"], "runtime_error")

    def test_typed_errors_map_to_stable_codes(self):
        self.assertEqual(_error_code(ChecksumMismatch("bad")), "checksum_mismatch")
        self.assertEqual(_error_code(OutputConflict("exists")), "output_conflict")

    def test_download_help_documents_explicit_login(self):
        result = self.run_cli("hf", "download", "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--allow-login", result.stdout)
        self.assertIn("--no-login", result.stdout)


if __name__ == "__main__":
    unittest.main()
