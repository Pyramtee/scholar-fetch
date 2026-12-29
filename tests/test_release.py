"""Offline tests for the release artifact verifier."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess as sp
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "scripts" / "verify_release.py"


class ReleaseVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.wheel = self.directory / "scholar_fetch-0.2.0-py3-none-any.whl"
        self.sdist = self.directory / "scholar_fetch-0.2.0.tar.gz"
        self.sbom = self.directory / "sbom.spdx.json"

        with zipfile.ZipFile(self.wheel, "w") as archive:
            archive.writestr(
                "scholar_fetch-0.2.0.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: scholar-fetch\nVersion: 0.2.0\n",
            )
            archive.writestr(
                "scholar_fetch-0.2.0.dist-info/WHEEL",
                "Wheel-Version: 1.0\nGenerator: test\n",
            )

        with tarfile.open(self.sdist, "w:gz") as archive:
            for name, content in (
                ("PKG-INFO", b"Metadata-Version: 2.1\nName: scholar-fetch\n"),
                ("pyproject.toml", b"[build-system]\nrequires = []\n"),
                ("src/scholar_fetch/__init__.py", b'__version__ = "0.2.0"\n'),
            ):
                member = tarfile.TarInfo(f"scholar_fetch-0.2.0/{name}")
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))

        self.sbom.write_text(
            json.dumps({"spdxVersion": "SPDX-2.3", "name": "test-sbom"}),
            encoding="utf-8",
        )
        self.write_checksums()

    def tearDown(self):
        self.temporary.cleanup()

    def write_checksums(self):
        lines = []
        for path in (self.wheel, self.sdist, self.sbom):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  {path.name}\n")
        (self.directory / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")

    def run_verifier(self) -> sp.CompletedProcess[str]:
        return sp.run(
            [sys.executable, str(VERIFIER), str(self.directory)],
            check=False,
            capture_output=True,
            text=True,
        )

    def test_valid_release_directory(self):
        result = self.run_verifier()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Verified 3 SHA-256 entries", result.stdout)
        self.assertIn("Verified 1 wheel(s) and 1 sdist(s)", result.stdout)
        self.assertIn("Verified SBOM: sbom.spdx.json", result.stdout)

    def test_checksum_mismatch_is_rejected(self):
        self.wheel.write_bytes(b"changed after checksums were generated")
        result = self.run_verifier()
        self.assertEqual(result.returncode, 1)
        self.assertIn("checksum mismatch", result.stderr)

    def test_missing_sbom_is_rejected(self):
        self.sbom.unlink()
        result = self.run_verifier()
        self.assertEqual(result.returncode, 1)
        self.assertIn("SBOM not found", result.stderr)

    def test_unreadable_wheel_is_rejected(self):
        self.wheel.write_bytes(b"not a zip archive")
        self.write_checksums()
        result = self.run_verifier()
        self.assertEqual(result.returncode, 1)
        self.assertIn("wheel is not readable", result.stderr)

    def test_unreadable_sdist_is_rejected(self):
        self.sdist.write_bytes(b"not a tar archive")
        self.write_checksums()
        result = self.run_verifier()
        self.assertEqual(result.returncode, 1)
        self.assertIn("sdist is not readable", result.stderr)

    def test_uncovered_distribution_is_rejected(self):
        extra = self.directory / "extra-py3-none-any.whl"
        extra.write_bytes(self.wheel.read_bytes())
        result = self.run_verifier()
        self.assertEqual(result.returncode, 1)
        self.assertIn("not covered by SHA256SUMS", result.stderr)

    def test_unsafe_checksum_path_is_rejected(self):
        (self.directory / "SHA256SUMS").write_text(
            f"{'0' * 64}  ../outside.whl\n", encoding="utf-8"
        )
        result = self.run_verifier()
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsafe filename", result.stderr)


if __name__ == "__main__":
    unittest.main()
