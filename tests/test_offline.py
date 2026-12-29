"""Offline regression checks. No real credentials, browser, downloads or account actions."""

import json
import os
import socket
import subprocess as sp
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from scholar_fetch import auth, channel, output
from scholar_fetch.errors import AuthStateError, ScholarFetchError
from scholar_fetch.packages import ENV, sha256


class Checks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.src = self.base / "stage"
        self.dest = self.base / "dest"
        self.src.mkdir()
        self.dest.mkdir()
        (self.src / "tiny").write_bytes(b"ok")
        self.data = {"schema_version": 1, "files": [{"path": "tiny", "size": 2}]}

    def test_network_guard_is_active(self):
        with self.assertRaisesRegex(AssertionError, "must not access the network"):
            socket.create_connection(("example.com", 443))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            with self.assertRaisesRegex(AssertionError, "must not access the network"):
                connection.connect(("example.com", 443))

    def test_provider_selection(self):
        provider = Mock()
        provider.name = "manual"
        with patch.object(auth, "get_provider", return_value=provider):
            self.assertEqual(
                auth.status(Mock(), {"campus_provider": "manual"})["provider"], "manual"
            )

    def test_no_login(self):
        provider = Mock()
        provider.name = "manual"
        provider.status.return_value = "login_required"
        with patch.object(auth, "get_provider", return_value=provider):
            with self.assertRaises(ScholarFetchError):
                auth.authorize(
                    Mock(),
                    {"campus_provider": "manual", "cache_dir": self.base},
                    allow=False,
                )
        provider.login.assert_not_called()

    def test_login_once(self):
        for state in ("success", "manual_verification", "rejected"):
            provider = Mock()
            provider.name = "manual"
            provider.status.side_effect = ["login_required", "login_required", "ready"]
            provider.login.return_value = {"state": state}
            with (
                patch.object(auth, "get_provider", return_value=provider),
                patch.object(auth.time, "sleep"),
            ):
                config = {"campus_provider": "manual", "cache_dir": self.base}
                if state == "success":
                    self.assertEqual(
                        auth.authorize(Mock(), config, allow=True), "ready"
                    )
                else:
                    with self.assertRaises(AuthStateError):
                        auth.authorize(Mock(), config, allow=True)
                provider.login.assert_called_once()

    def test_refuse_conflict(self):
        (self.dest / "tiny").write_bytes(b"no")
        with self.assertRaises(FileExistsError):
            output.publish(self.src, self.dest, self.data, None)
        self.assertEqual((self.dest / "tiny").read_bytes(), b"no")

    def test_reject_wrong_digest(self):
        with self.assertRaises(ValueError):
            output.publish(self.src, self.dest, self.data, "0" * 64)
        self.data["files"][0]["lfs_sha256"] = "1" * 64
        with self.assertRaises(ValueError):
            output.publish(self.src, self.dest, self.data, None)
        self.assertFalse((self.dest / "tiny").exists())

    def test_no_empty_placeholder(self):
        (self.src / "tiny").write_bytes(b"")
        with self.assertRaises(ValueError):
            output.publish(self.src, self.dest, self.data, None)
        self.assertFalse((self.dest / "tiny").exists())

    def test_manifest(self):
        digest = sha256(self.src / "tiny")
        output.publish(self.src, self.dest, self.data, digest)
        manifest = self.dest / ".scholar-fetch/test/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(self.data))
        output.verify(manifest)
        (self.dest / "tiny").write_bytes(b"XX")
        with self.assertRaises(ValueError):
            output.verify(manifest)

    def test_links_and_special_files(self):
        for key in (
            "../x",
            "a/../b",
            "/tmp/test",
            "a//b",
            ".scholar-fetch/lock",
            ".cache/f",
            "a\nb",
        ):
            with self.assertRaises(ValueError):
                output.filename(key)
        (self.dest / "link").symlink_to(self.base)
        with self.assertRaises(ValueError):
            output.destination(self.dest, "link/tiny")
        (self.src / "unsafe").symlink_to(self.base)
        with self.assertRaises(ValueError):
            output.check_tree(self.src)
        (self.src / "unsafe").unlink()
        os.mkfifo(self.src / "pipe")
        with self.assertRaises(ValueError):
            output.check_tree(self.src)

    def test_trust(self):
        profile = json.loads((ROOT / "src/scholar_fetch/profiles/v2.json").read_text())
        for ip in ("127.0.0.1", "1.1.1.1", "205.164.50.192"):
            with self.assertRaises(ValueError):
                channel.validate(
                    {"targets": {"huggingface.co": ip}, "trust": ""}, profile
                )
        self.assertNotIn(
            "badvalue",
            channel.sanitized("failed https://example.com/x?signature=badvalue"),
        )

    def test_sandbox_guard(self):
        proc = sp.run(
            [
                "/usr/bin/python3",
                "-I",
                ROOT / "src/scholar_fetch/sandbox/probe.py",
                "activate",
            ],
            check=False,
            capture_output=True,
            env=ENV,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"isolated Bubblewrap", proc.stderr)

    def test_cli_flags_and_env(self):
        self.assertFalse(
            {
                "http_proxy",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "SSH_AUTH_SOCK",
                "HF_TOKEN",
                "HF_ENDPOINT",
            }
            & ENV.keys()
        )
        app = ROOT / "scholar-fetch"
        for argv in (["--json", "docs"], ["docs", "--json"]):
            data = json.loads(sp.check_output([app, *argv], env=ENV))
            self.assertTrue(Path(data["agent"]).is_file())
        result = sp.run(
            [app, "--json", "hf", "download", "repo", "../x"],
            capture_output=True,
            check=False,
            env=ENV,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "ValueError")


if __name__ == "__main__":
    unittest.main(verbosity=2)
