"""Offline checks for sandbox paths, runtime discovery, and bounded logs."""

import importlib.util
import json
import os
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "scholar_fetch"
NET = PACKAGE / "sandbox" / "net.py"
PROBE = PACKAGE / "sandbox" / "probe.py"
BOOTSTRAP = PACKAGE / "sandbox" / "bootstrap.py"


class SandboxConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def load_net(self, **overrides):
        config = {
            "bwrap": str(self.work / "bwrap"),
            "hf_prefix": str(self.work / "hf"),
        }
        config.update(overrides)
        (self.work / "site.json").write_text(json.dumps(config))
        previous = Path.cwd()
        os.chdir(self.work)
        try:
            spec = importlib.util.spec_from_file_location("sandbox_net_test", NET)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            os.chdir(previous)
        return module

    def test_package_and_work_paths(self):
        net = self.load_net(max_log_bytes=1024)
        self.assertEqual(net.APP, PACKAGE)
        self.assertEqual(net.DIR, self.work)
        self.assertEqual(net.PROG, self.work / "bwrap")
        self.assertEqual(net.PROBE, PACKAGE / "sandbox" / "probe.py")
        self.assertEqual(net.PROFILE, self.work / "profile.json")
        self.assertEqual(net.adapter_path("gcs"), PACKAGE / "gcs_adapter.py")
        self.assertEqual(net.adapter_path("hf"), PACKAGE / "hf_adapter.py")
        with self.assertRaises(ValueError):
            net.adapter_path("other")
        self.assertNotIn('APP / "site.json"', NET.read_text())

    def test_default_log_limit(self):
        net = self.load_net()
        self.assertEqual(net.MAX_LOG_BYTES, 16 * 1024 * 1024)

    def test_dynamic_python_runtime(self):
        net = self.load_net()
        executable = self.work / "python" / "bin" / "python3.12"
        stdlib = self.work / "python" / "lib" / "python3.12"
        executable.parent.mkdir(parents=True)
        stdlib.mkdir(parents=True)
        executable.write_text("")
        with (
            patch.object(net.sys, "executable", str(executable)),
            patch.object(net.sysconfig, "get_path", return_value=str(stdlib)),
            patch.object(net.sysconfig, "get_config_var", return_value=None),
            patch.object(net.platform, "machine", return_value="aarch64"),
        ):
            self.assertEqual(
                net.python_runtime(),
                (executable.resolve(), stdlib.resolve(), "aarch64-linux-gnu"),
            )
        self.assertEqual(net.PYTHON, Path(sys.executable).resolve())
        self.assertEqual(net.STDLIB, Path(sysconfig.get_path("stdlib")).resolve())
        self.assertEqual(
            net.HELPER_LIBDIR, self.work / "helper" / "usr" / "lib" / net.MULTIARCH
        )

    def test_hf_prefix_comes_from_work_config(self):
        net = self.load_net(hf_prefix=str(self.work / "venv"))
        self.assertEqual(net.hf_prefix(), self.work / "venv")

    def test_dynamic_paths_are_used_by_launcher(self):
        source = NET.read_text()
        self.assertIn('SYSTEM_PYTHON, "-I", "-S", "/probe.py"', source)
        self.assertIn("str(STDLIB), SYSTEM_STDLIB", source)
        self.assertIn('cmd += ["--ro-bind", str(p), str(p)]', source)
        self.assertIn('str(PROBE), "/probe.py"', source)
        self.assertIn('str(PROFILE), "/profile.json"', source)
        self.assertIn('"/adapter-root"', source)
        self.assertIn("RANGE_DOWNLOAD", source)
        self.assertIn('"/range_download.py"', source)
        self.assertIn("SCHOLAR_FETCH_ADAPTER_MODULE", PROBE.read_text())

    def test_bootstrap_runs_package_module_with_relative_imports(self):
        package = self.work / "example_plugin"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
        (package / "adapter.py").write_text(
            "import __main__\n"
            "from pathlib import Path\n"
            "from .helper import VALUE\n"
            "if __name__ != '__main__':\n"
            "    raise RuntimeError('adapter was not run as __main__')\n"
            "if Path(__main__.__file__).resolve() != Path(__file__).resolve():\n"
            "    raise RuntimeError('__main__ does not refer to the adapter')\n"
            "print(VALUE)\n",
            encoding="utf-8",
        )
        env = dict(
            os.environ,
            SCHOLAR_FETCH_ADAPTER_ROOT=str(self.work),
            SCHOLAR_FETCH_ADAPTER_MODULE="example_plugin.adapter",
        )
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(BOOTSTRAP)],
            cwd=self.work,
            env=env,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertEqual(result.stdout.strip(), "42")
        self.assertEqual(result.stderr, "")

    def test_non_hf_runtime_receives_curl_ca_environment(self):
        source = PROBE.read_text()
        self.assertIn('CURL_CA_BUNDLE="/tmp/limited.crt"', source)
        self.assertIn('SSL_CERT_FILE="/tmp/limited.crt"', source)
        self.assertIn('REQUESTS_CA_BUNDLE="/tmp/limited.crt"', source)

    def test_log_tail_is_bounded_and_marked(self):
        net = self.load_net(max_log_bytes=128)
        tail = net.LogTail(128)
        tail.write(b"first")
        self.assertEqual(tail.value(), b"first")
        tail.write(b"x" * 1000 + b"RESULT tail")
        value = tail.value()
        self.assertLessEqual(len(value), 128)
        self.assertIn(net.LOG_TRUNCATED, value)
        self.assertTrue(value.endswith(b"RESULT tail"))

    def test_run_logged_bounds_subprocess_output(self):
        net = self.load_net(max_log_bytes=128)
        log = self.work / "fetch.log"
        script = (
            "import sys; "
            "sys.stdout.buffer.write(b'x' * 10000 + b'RESULT tail'); "
            "sys.stdout.buffer.flush()"
        )
        rc = net.run_logged([sys.executable, "-I", "-c", script], log, 5, [], 128)
        self.assertEqual(rc, 0)
        value = log.read_bytes()
        self.assertLessEqual(len(value), 128)
        self.assertIn(net.LOG_TRUNCATED, value)
        self.assertTrue(value.endswith(b"RESULT tail"))

    def test_no_hardcoded_python_or_architecture(self):
        for path in (NET, PROBE):
            source = path.read_text()
            for value in (
                "/usr/bin/python3.10",
                "/usr/lib/python3.10",
                "x86_64-linux-gnu",
            ):
                with self.subTest(path=path, value=value):
                    self.assertNotIn(value, source)
        source = PROBE.read_text()
        self.assertIn("socket.SOCK_RAW", source)
        self.assertIn("SCHOLAR_FETCH_GCS_PYTHON", source)
        source = NET.read_text()
        self.assertIn("nft_drop_packets", source)
        self.assertIn("ConnectionRefusedError", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
