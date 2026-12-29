"""Offline tests for reproducible HF runtime management."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess as sp
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import runtime
from scholar_fetch.errors import ConfigError


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config = {"cache_dir": self.base / "cache", "http_timeout": 30}
        self.lock = runtime._load_lock()
        self.prefix, self.marker = runtime._managed_paths(self.config, self.lock)
        self.verification = {
            "version": self.lock.hub_version,
            "python_version": "3.12.0",
            "packages": {"huggingface-hub": self.lock.hub_version},
            "missing": [],
            "mismatched": {},
        }
        base_python = patch.object(
            runtime, "_base_python", return_value=Path("/usr/bin/python3")
        )
        base_python.start()
        self.addCleanup(base_python.stop)

    def make_python(self, prefix: Path) -> Path:
        executable = prefix / "bin" / "python3"
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text("", encoding="utf-8")
        executable.chmod(0o755)
        return executable

    def completed(self, verification=None) -> sp.CompletedProcess:
        payload = self.verification if verification is None else verification
        return sp.CompletedProcess([], 0, json.dumps(payload), "")

    def write_marker(self, **overrides) -> None:
        marker = {
            "schema_version": 1,
            "lock_sha256": self.lock.sha256,
            "huggingface_hub": self.lock.hub_version,
            "installer": "uv",
            "python_version": "3.12.0",
        }
        marker.update(overrides)
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps(marker), encoding="utf-8")

    def uv_run(self, command, **kwargs):
        if command[0] == "/test/uv" and "venv" in command:
            self.make_python(Path(command[-1]))
        if "-c" in command:
            return self.completed()
        return sp.CompletedProcess(command, 0, "", "")

    def pip_run(self, command, **kwargs):
        if "-c" in command:
            return self.completed()
        if "-m" in command and "venv" in command:
            self.make_python(Path(command[-1]))
        return sp.CompletedProcess(command, 0, "", "")

    def test_subprocess_env_preserves_configured_package_index(self):
        with patch.dict(
            os.environ,
            {"PIP_INDEX_URL": "https://mirror.example/simple"},
            clear=True,
        ):
            env = runtime._subprocess_env()
        self.assertEqual(env["PIP_INDEX_URL"], "https://mirror.example/simple")

    def test_lock_is_fully_pinned_and_hashed(self):
        self.assertEqual(self.lock.hub_version, "1.31.0")
        self.assertGreater(len(self.lock.requirements), 10)
        self.assertEqual(
            self.lock.sha256, hashlib.sha256(runtime.LOCK_PATH.read_bytes()).hexdigest()
        )
        self.assertIn("python_full_version < '3.11'", runtime.LOCK_PATH.read_text())
        self.assertIn("python_full_version >= '3.11'", runtime.LOCK_PATH.read_text())

    def test_lock_bytes_select_a_distinct_managed_cache_entry(self):
        self.make_python(self.prefix)
        self.write_marker()
        changed_lock = self.base / "requirements-hf.lock"
        changed_lock.write_bytes(runtime.LOCK_PATH.read_bytes() + b"\n# changed\n")
        changed_sha256 = hashlib.sha256(changed_lock.read_bytes()).hexdigest()
        expected = (
            self.config["cache_dir"] / "runtimes" / "hf" / changed_sha256 / "venv"
        )
        with (
            patch.object(runtime, "LOCK_PATH", changed_lock),
            patch.object(runtime.shutil, "which", return_value=None),
            patch.object(runtime.sp, "run", side_effect=self.pip_run),
        ):
            result = runtime.ensure_hf_runtime(self.config)
        self.assertEqual(result, expected)
        self.assertNotEqual(result, self.prefix)
        self.assertTrue(self.prefix.exists())
        marker = json.loads(
            (expected / runtime.MARKER_NAME).read_text(encoding="utf-8")
        )
        self.assertEqual(marker["lock_sha256"], changed_sha256)

    def test_explicit_prefix_is_verified_and_returned(self):
        prefix = self.base / "explicit"
        executable = self.make_python(prefix)
        config = {**self.config, "hf_prefix": str(prefix)}
        with (
            patch.object(runtime.shutil, "which") as which,
            patch.object(runtime.sp, "run", return_value=self.completed()) as run,
        ):
            result = runtime.ensure_hf_runtime(config)
        self.assertEqual(result, prefix)
        which.assert_not_called()
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[0], str(executable))
        self.assertIn("-I", command)
        self.assertNotIn("HF_TOKEN", run.call_args.kwargs["env"])

    def test_explicit_prefix_must_have_python(self):
        config = {**self.config, "hf_prefix": self.base / "missing"}
        with self.assertRaisesRegex(ConfigError, "HF Python 不可用"):
            runtime.ensure_hf_runtime(config)

    def test_explicit_prefix_rejects_invalid_path_values(self):
        for value in (True, 42, b"/tmp/hf", "", "   "):
            with self.subTest(value=value), patch.object(runtime.sp, "run") as run:
                with self.assertRaises(ConfigError):
                    runtime.ensure_hf_runtime({**self.config, "hf_prefix": value})
            run.assert_not_called()

    def test_explicit_prefix_version_mismatch_is_rejected(self):
        prefix = self.base / "explicit"
        self.make_python(prefix)
        wrong = {**self.verification, "version": "0.0.0"}
        with patch.object(runtime.sp, "run", return_value=self.completed(wrong)):
            with self.assertRaisesRegex(ConfigError, "版本不符"):
                runtime.ensure_hf_runtime({**self.config, "hf_prefix": prefix})

    def test_managed_cache_hit_is_reused(self):
        self.make_python(self.prefix)
        self.write_marker()
        with (
            patch.object(runtime.shutil, "which") as which,
            patch.object(runtime.sp, "run", return_value=self.completed()) as run,
        ):
            result = runtime.ensure_hf_runtime(self.config)
        self.assertEqual(result, self.prefix)
        which.assert_not_called()
        run.assert_called_once()

    def test_existing_valid_environment_without_marker_is_adopted(self):
        self.make_python(self.prefix)
        with patch.object(runtime.sp, "run", return_value=self.completed()):
            result = runtime.ensure_hf_runtime(self.config)
        self.assertEqual(result, self.prefix)
        marker = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(marker["installer"], "adopted")
        self.assertEqual(marker["lock_sha256"], self.lock.sha256)

    def test_uv_creates_and_installs_locked_runtime(self):
        with (
            patch.object(runtime.shutil, "which", return_value="/test/uv"),
            patch.object(runtime.sp, "run", side_effect=self.uv_run) as run,
        ):
            result = runtime.ensure_hf_runtime(self.config)
        self.assertEqual(result, self.prefix)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][:3], ["/test/uv", "venv", "--python"])
        self.assertIn("--require-hashes", commands[1])
        self.assertIn(str(runtime.LOCK_PATH), commands[1])
        self.assertIn("-I", commands[2])
        marker = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(marker["installer"], "uv")

    def test_uv_failure_falls_back_to_venv_and_pip(self):
        def run(command, **kwargs):
            if command[0] == "/test/uv":
                if "venv" in command:
                    self.make_python(Path(command[-1]))
                raise sp.CalledProcessError(
                    1,
                    command,
                    output="",
                    stderr="uv failed https://example.test/?token=x",
                )
            return self.pip_run(command, **kwargs)

        with (
            patch.object(runtime.shutil, "which", return_value="/test/uv"),
            patch.object(runtime.sp, "run", side_effect=run) as mocked_run,
        ):
            result = runtime.ensure_hf_runtime(self.config)
        self.assertEqual(result, self.prefix)
        commands = [call.args[0] for call in mocked_run.call_args_list]
        self.assertTrue(
            any("-m" in command and "pip" in command for command in commands)
        )
        marker = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(marker["installer"], "pip")

    def test_pip_is_used_when_uv_is_unavailable(self):
        with (
            patch.object(runtime.shutil, "which", return_value=None),
            patch.object(runtime.sp, "run", side_effect=self.pip_run) as run,
        ):
            result = runtime.ensure_hf_runtime(self.config)
        self.assertEqual(result, self.prefix)
        pip_commands = [
            call.args[0] for call in run.call_args_list if "pip" in call.args[0]
        ]
        self.assertTrue(pip_commands)
        self.assertNotIn("--isolated", pip_commands[0])
        marker = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(marker["installer"], "pip")

    def test_repair_replaces_broken_managed_runtime(self):
        self.make_python(self.prefix)
        sentinel = self.prefix / "broken-sentinel"
        sentinel.write_text("old", encoding="utf-8")
        self.write_marker(lock_sha256="0" * 64)
        with (
            patch.object(runtime.shutil, "which", return_value="/test/uv"),
            patch.object(runtime.sp, "run", side_effect=self.uv_run),
        ):
            result = runtime.repair_hf_runtime(self.config)
        self.assertEqual(result, self.prefix)
        self.assertFalse(sentinel.exists())
        marker = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(marker["lock_sha256"], self.lock.sha256)

    def test_repair_explicit_prefix_only_verifies_it(self):
        prefix = self.base / "explicit"
        self.make_python(prefix)
        sentinel = prefix / "user-file"
        sentinel.write_text("keep", encoding="utf-8")
        with (
            patch.object(runtime.shutil, "which") as which,
            patch.object(runtime.sp, "run", return_value=self.completed()) as run,
        ):
            result = runtime.repair_hf_runtime({**self.config, "hf_prefix": prefix})
        self.assertEqual(result, prefix)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        which.assert_not_called()
        run.assert_called_once()

    def test_status_reports_missing_ready_and_broken(self):
        with patch.object(runtime.sp, "run") as run:
            missing = runtime.hf_runtime_status(self.config)
        run.assert_not_called()
        self.assertEqual(missing["status"], "missing")

        self.make_python(self.prefix)
        self.write_marker()
        with patch.object(runtime.sp, "run", return_value=self.completed()):
            ready = runtime.hf_runtime_status(self.config)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["installed_huggingface_hub"], self.lock.hub_version)

        self.write_marker(lock_sha256="0" * 64)
        with patch.object(runtime.sp, "run") as run:
            broken = runtime.hf_runtime_status(self.config)
        run.assert_not_called()
        self.assertEqual(broken["status"], "broken")
        self.assertIn("摘要不符", broken["error"])

    def test_marker_digest_mismatch_is_rejected(self):
        self.make_python(self.prefix)
        self.write_marker(lock_sha256="0" * 64)
        with patch.object(runtime.sp, "run") as run:
            with self.assertRaisesRegex(ConfigError, "摘要不符"):
                runtime.ensure_hf_runtime(self.config)
        run.assert_not_called()

    def test_cached_dependency_version_mismatch_is_rejected(self):
        self.make_python(self.prefix)
        self.write_marker()
        wrong = {
            **self.verification,
            "mismatched": {"httpx": {"expected": "==0.29.0", "actual": "0.0.0"}},
        }
        with patch.object(runtime.sp, "run", return_value=self.completed(wrong)):
            with self.assertRaisesRegex(ConfigError, "依赖版本不符"):
                runtime.ensure_hf_runtime(self.config)

    def test_import_failure_is_config_error(self):
        prefix = self.base / "explicit"
        self.make_python(prefix)
        failure = sp.CalledProcessError(
            1, ["python"], output="", stderr="ModuleNotFoundError: huggingface_hub"
        )
        with patch.object(runtime.sp, "run", side_effect=failure):
            with self.assertRaisesRegex(ConfigError, "ModuleNotFoundError"):
                runtime.ensure_hf_runtime({**self.config, "hf_prefix": prefix})

    def test_timeout_is_config_error_even_after_pip_fallback(self):
        with (
            patch.object(runtime.shutil, "which", return_value="/test/uv"),
            patch.object(
                runtime.sp,
                "run",
                side_effect=sp.TimeoutExpired(["command"], 300),
            ),
        ):
            with self.assertRaisesRegex(ConfigError, "超时"):
                runtime.ensure_hf_runtime(self.config)
        self.assertFalse(self.prefix.exists())

    def test_malformed_lock_is_config_error(self):
        lock = self.base / "bad.lock"
        lock.write_text("huggingface_hub>=1\n", encoding="utf-8")
        with patch.object(runtime, "LOCK_PATH", lock):
            with self.assertRaisesRegex(ConfigError, "精确版本固定"):
                runtime.ensure_hf_runtime(self.config)


if __name__ == "__main__":
    unittest.main(verbosity=2)
