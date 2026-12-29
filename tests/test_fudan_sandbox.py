"""Offline tests for the generic browser network namespace wrapper."""

from __future__ import annotations

import io
import json
import os
import re
import signal
import subprocess as sp
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.campus import FudanProvider, ProviderContext, fudan  # noqa: E402
from scholar_fetch.errors import AuthStateError, ConfigError  # noqa: E402
from scholar_fetch.sandbox import browser_sandbox  # noqa: E402


class RecordingStdin(io.BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return super().write(data)


class FakeProcess:
    def __init__(self, pid: int, stdout=None, effects=None, ready_fds=()) -> None:
        self.pid = pid
        self.stdout = stdout
        self.stdin = RecordingStdin() if pid == 101 else None
        self.stderr = io.BytesIO() if pid == 101 else None
        self.returncode: int | None = None
        self.kill = Mock()
        self.wait = Mock(return_value=0)
        self.communicate_calls: list[tuple[bytes | None, float | None]] = []
        self._effects = list(effects or [(b'{"state":"success"}', b"")])
        for fd in ready_fds:
            os.write(fd, b"1")
            os.close(fd)

    def communicate(self, input=None, timeout=None):
        self.communicate_calls.append((input, timeout))
        effect = self._effects.pop(0) if len(self._effects) > 1 else self._effects[0]
        if isinstance(effect, BaseException):
            raise effect
        self.returncode = 0
        return effect


def ready_process(pid: int = 101, effects=None) -> FakeProcess:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, browser_sandbox._READY + b"303\n")
    os.close(write_fd)
    stdout = os.fdopen(read_fd, "rb", buffering=0)
    return FakeProcess(pid, stdout=stdout, effects=effects)


class BrowserSandboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.good = self.work / "good-tool"
        self.good.write_text("#!/bin/sh\nexit 0\n")
        self.good.chmod(0o700)
        self.options = {
            "chromium": "/usr/bin/chromium",
            "portal": "192.0.2.10",
            "idp": "192.0.2.11",
            "credentials": {
                "account": "dummy-account",
                "password": "dummy-password",
            },
        }
        self.command = ["/usr/bin/node", "browser_login.mjs"]
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.work)}

    def invoke(
        self, main: FakeProcess, nat: FakeProcess, killpg_mock=None, **overrides
    ):
        calls = []

        def popen(command, **kwargs):
            calls.append((command, kwargs))
            if len(calls) == 1:
                return main
            nat.ready_fds = kwargs["pass_fds"]
            ready_fd, exit_fd = nat.ready_fds
            os.write(ready_fd, b"1")
            os.close(ready_fd)
            os.close(exit_fd)
            return nat

        arguments = {
            "command": self.command,
            "options": self.options,
            "work": self.work,
            "portal_ips": ["192.0.2.10", "192.0.2.11"],
            "timeout": 5,
            "env": self.env,
            "slirp4netns": self.good,
            "nft": self.good,
            "unshare": self.good,
        }
        arguments.update(overrides)
        killpg_patch = (
            patch.object(browser_sandbox.os, "killpg")
            if killpg_mock is None
            else patch.object(browser_sandbox.os, "killpg", killpg_mock)
        )
        with (
            patch.object(browser_sandbox.sp, "Popen", side_effect=popen) as popen_mock,
            killpg_patch as killpg,
        ):
            result = browser_sandbox.run(**arguments)
        return result, calls, popen_mock, killpg

    def test_namespace_handshake_and_credentials_use_stdin(self):
        main = ready_process()
        nat = FakeProcess(202)

        result, calls, popen_mock, killpg = self.invoke(main, nat)

        self.assertEqual(result, (b'{"state":"success"}', b""))
        self.assertEqual(popen_mock.call_count, 2)
        supervisor, supervisor_kwargs = calls[0]
        self.assertEqual(
            supervisor[1:5],
            ["-U", "-n", "--map-current-user", "--keep-caps"],
        )
        self.assertEqual(supervisor[5], sys.executable)
        self.assertNotIn("-r", supervisor)
        self.assertNotIn("--map-root-user", supervisor)
        self.assertIn("--inside", supervisor)
        self.assertEqual(supervisor_kwargs["start_new_session"], True)
        self.assertEqual(supervisor_kwargs["stdin"], sp.PIPE)
        self.assertEqual(supervisor_kwargs["stdout"], sp.PIPE)
        self.assertEqual(supervisor_kwargs["stderr"], sp.PIPE)
        outside_net_ns = os.readlink("/proc/self/ns/net")
        self.assertEqual(supervisor_kwargs["env"]["OUTSIDE_NET_NS"], outside_net_ns)
        self.assertEqual(
            supervisor_kwargs["env"]["SCHOLAR_FETCH_UNSHARE"], str(self.good)
        )

        slirp, slirp_kwargs = calls[1]
        for flag in (
            "--configure",
            "--disable-host-loopback",
            "--enable-sandbox",
            "--enable-seccomp",
        ):
            self.assertIn(flag, slirp)
        self.assertEqual(slirp[-2:], ["303", "tap0"])
        self.assertEqual(slirp_kwargs["start_new_session"], True)
        self.assertEqual(slirp_kwargs["pass_fds"], tuple(nat.ready_fds))
        self.assertEqual(
            slirp[slirp.index("--ready-fd") + 1], str(slirp_kwargs["pass_fds"][0])
        )
        self.assertEqual(
            slirp[slirp.index("--exit-fd") + 1], str(slirp_kwargs["pass_fds"][1])
        )
        self.assertEqual(slirp_kwargs["env"]["OUTSIDE_NET_NS"], outside_net_ns)

        self.assertEqual(main.stdin.written, [b"go\n"])
        payload, _timeout = main.communicate_calls[0]
        self.assertEqual(json.loads(payload), self.options)
        self.assertEqual(payload, json.dumps(self.options).encode())
        combined_commands = " ".join(supervisor + slirp)
        self.assertNotIn("dummy-account", combined_commands)
        self.assertNotIn("dummy-password", combined_commands)
        self.assertNotIn("dummy-account", repr(self.env))
        self.assertNotIn("dummy-password", repr(self.env))
        killpg.assert_any_call(main.pid, signal.SIGKILL)
        killpg.assert_any_call(nat.pid, signal.SIGKILL)

    def test_inside_installs_only_the_requested_ipv4_rules(self):
        stdout = Mock()
        stdout.buffer = io.BytesIO()
        stderr = io.StringIO()
        ips = ["192.0.2.10", "192.0.2.11"]
        argv = [
            "--inside",
            str(self.good),
            json.dumps(ips),
            "/bin/true",
        ]
        helper = Mock(pid=303)

        with (
            patch.object(browser_sandbox.sys, "stdout", stdout),
            patch.object(browser_sandbox.sys, "stderr", stderr),
            patch.object(browser_sandbox.os, "read", return_value=b"go\n"),
            patch.dict(
                browser_sandbox.os.environ,
                {"OUTSIDE_NET_NS": "net:[outside]"},
            ),
            patch.object(
                browser_sandbox.os, "readlink", return_value="net:[inside]"
            ) as readlink,
            patch.object(browser_sandbox, "_start_slirp_helper", return_value=helper),
            patch.object(browser_sandbox, "_join_network_namespace") as join_netns,
            patch.object(browser_sandbox.sp, "run") as nft_run,
            patch.object(browser_sandbox.os, "execvpe") as execute,
        ):
            status = browser_sandbox._inside_main(argv)

        self.assertEqual(status, 0)
        self.assertEqual(stdout.buffer.getvalue(), b"namespace ready\n303\n")
        self.assertEqual(stderr.getvalue(), "")
        readlink.assert_called_once_with("/proc/self/ns/net")
        join_netns.assert_called_once_with(303)
        nft_run.assert_called_once()
        self.assertEqual(nft_run.call_args.args[0], [str(self.good), "-f", "-"])
        script = nft_run.call_args.kwargs["input"].decode()
        self.assertEqual(script.count("policy drop;"), 3)
        self.assertIn(
            "ip daddr { 192.0.2.10, 192.0.2.11 } tcp dport 443 accept", script
        )
        self.assertEqual(re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", script), ips)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[:2], ("/bin/true", ["/bin/true"]))

    def test_inside_rejects_unchanged_network_namespace(self):
        stdout = Mock()
        stdout.buffer = io.BytesIO()
        argv = [
            "--inside",
            str(self.good),
            json.dumps(["192.0.2.10", "192.0.2.11"]),
            "/bin/true",
        ]
        helper = Mock(pid=303)

        with (
            patch.object(browser_sandbox.sys, "stdout", stdout),
            patch.object(browser_sandbox.sys, "stderr", io.StringIO()),
            patch.object(browser_sandbox.os, "read", return_value=b"go\n"),
            patch.dict(
                browser_sandbox.os.environ,
                {"OUTSIDE_NET_NS": "net:[same]"},
            ),
            patch.object(browser_sandbox.os, "readlink", return_value="net:[same]"),
            patch.object(browser_sandbox, "_start_slirp_helper", return_value=helper),
            patch.object(browser_sandbox, "_join_network_namespace") as join_netns,
            patch.object(browser_sandbox.sp, "run") as nft_run,
            patch.object(browser_sandbox.os, "execvpe") as execute,
        ):
            status = browser_sandbox._inside_main(argv)

        self.assertEqual(status, browser_sandbox._NAMESPACE_FAILED)
        self.assertEqual(stdout.buffer.getvalue(), b"namespace ready\n303\n")
        join_netns.assert_called_once_with(303)
        nft_run.assert_not_called()
        execute.assert_not_called()

    def test_slirp_helper_uses_a_separate_root_mapping(self):
        helper = Mock(pid=303)

        def popen(command, **kwargs):
            os.write(kwargs["pass_fds"][0], b"1")
            return helper

        with (
            patch.dict(
                browser_sandbox.os.environ,
                {"SCHOLAR_FETCH_UNSHARE": str(self.good)},
            ),
            patch.object(browser_sandbox.sp, "Popen", side_effect=popen) as spawn,
        ):
            result = browser_sandbox._start_slirp_helper()

        self.assertIs(result, helper)
        command = spawn.call_args.args[0]
        self.assertEqual(command[0], str(self.good))
        self.assertEqual(command[1:3], ["-U", "-n"])
        self.assertIn("--map-user=0", command)
        self.assertIn("--map-group=0", command)
        self.assertIn("--keep-caps", command)
        self.assertIn("--slirp-helper", command)
        self.assertNotIn("-r", command)
        self.assertNotIn("--map-root-user", command)

    def test_go_control_bytes_do_not_consume_json(self):
        stream = io.BytesIO(b"go\n" + json.dumps(self.options).encode())
        with patch.object(
            browser_sandbox.os,
            "read",
            side_effect=lambda _fd, size: stream.read(size),
        ):
            self.assertTrue(browser_sandbox._wait_for_go())
        self.assertEqual(json.loads(stream.read()), self.options)

    def test_timeout_kills_both_process_groups(self):
        timeout = sp.TimeoutExpired(self.command, 5)
        main = ready_process(effects=[timeout, (b"", b"")])
        nat = FakeProcess(202)

        killpg = Mock()
        with self.assertRaises(sp.TimeoutExpired):
            self.invoke(main, nat, killpg_mock=killpg)

        kill_calls = [call.args for call in killpg.call_args_list]
        self.assertIn((main.pid, signal.SIGKILL), kill_calls)
        self.assertIn((nat.pid, signal.SIGKILL), kill_calls)
        self.assertEqual(
            main.communicate_calls[0][0], json.dumps(self.options).encode()
        )

    def test_missing_dependencies_fail_before_spawning(self):
        for keyword, label in (
            ("unshare", "unshare"),
            ("nft", "nft"),
            ("slirp4netns", "slirp4netns"),
        ):
            with self.subTest(keyword=keyword):
                overrides = {keyword: self.work / f"missing-{keyword}"}
                arguments = {
                    "command": self.command,
                    "options": self.options,
                    "work": self.work,
                    "portal_ips": ["192.0.2.10", "192.0.2.11"],
                    "timeout": 5,
                    "env": self.env,
                    "slirp4netns": self.good,
                    "nft": self.good,
                    "unshare": self.good,
                    **overrides,
                }
                with patch.object(browser_sandbox.sp, "Popen") as popen:
                    with self.assertRaisesRegex(ConfigError, label):
                        browser_sandbox.run(**arguments)
                    popen.assert_not_called()

    def test_slirp_failure_cleans_up_namespace(self):
        main = ready_process()
        nat = FakeProcess(202)
        calls = []

        def popen(command, **kwargs):
            calls.append((command, kwargs))
            if len(calls) == 1:
                return main
            for fd in kwargs["pass_fds"]:
                os.close(fd)
            return nat

        with (
            patch.object(browser_sandbox.sp, "Popen", side_effect=popen),
            patch.object(browser_sandbox.os, "killpg") as killpg,
        ):
            with self.assertRaisesRegex(ConfigError, "slirp4netns"):
                browser_sandbox.run(
                    self.command,
                    self.options,
                    self.work,
                    ["192.0.2.10", "192.0.2.11"],
                    5,
                    self.env,
                    self.good,
                    self.good,
                    self.good,
                )

        killpg.assert_any_call(main.pid, signal.SIGKILL)
        killpg.assert_any_call(nat.pid, signal.SIGKILL)
        self.assertEqual(main.stdin.written, [])

    def test_validation_errors_use_generic_browser_wording(self):
        arguments = [
            self.command,
            self.options,
            self.work,
            ["192.0.2.10", "192.0.2.11"],
            5,
            self.env,
            self.good,
            self.good,
            self.good,
        ]
        cases = [
            (0, [], "浏览器认证命令无效"),
            (2, self.work / "missing", "浏览器认证工作目录不存在"),
            (4, "not-a-number", "浏览器认证超时必须是数字"),
            (4, 0, "浏览器认证超时必须大于零"),
            (1, {"invalid": object()}, "浏览器认证选项无法序列化"),
        ]
        for index, value, message in cases:
            with self.subTest(message=message):
                invalid = list(arguments)
                invalid[index] = value
                with self.assertRaisesRegex(ConfigError, f"^{message}$"):
                    browser_sandbox.run(*invalid)


class BrowserSandboxCompatibilityTests(unittest.TestCase):
    def test_fudan_module_reexports_generic_sandbox(self):
        from scholar_fetch.campus import fudan_sandbox

        self.assertIs(fudan_sandbox.run, browser_sandbox.run)
        self.assertIs(fudan_sandbox._inside_main, browser_sandbox._inside_main)
        self.assertIs(fudan_sandbox._nft_script, browser_sandbox._nft_script)
        self.assertEqual(fudan_sandbox._READY, browser_sandbox._READY)


class FudanProviderSandboxIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "cache_dir": "/tmp/scholar-fetch-test-cache",
            "campus": {
                "portal_ip": "192.0.2.10",
                "idp_ip": "192.0.2.11",
                "node": "/usr/bin/node",
                "chromium": "/usr/bin/chromium",
            },
        }
        self.profile = {
            "packages": {
                "slirp4netns": {
                    "url": "https://example.invalid/slirp",
                    "sha256": "a" * 64,
                },
                "libslirp0": {
                    "url": "https://example.invalid/libslirp",
                    "sha256": "b" * 64,
                },
            }
        }
        self.credentials = {"account": "dummy", "password": "secret"}

    def test_provider_prepares_slirp_and_delegates_to_wrapper(self):
        self.config["profile_reference"] = "candidate"
        ctx = ProviderContext(channel=Mock(), config=self.config, timeout=7)
        with (
            patch.object(fudan, "load_profile", return_value=self.profile) as load,
            patch.object(fudan, "prepare") as prepare,
            patch.object(
                fudan.fudan_sandbox,
                "run",
                return_value=(b'{"state":"form_ready","submitted":false}', b""),
            ) as run,
        ):
            result = FudanProvider()._run_browser(ctx, self.credentials)

        self.assertEqual(result["state"], "form_ready")
        load.assert_called_once_with("candidate", config=self.config)
        prepare.assert_called_once()
        items = prepare.call_args.args[0]
        self.assertIn("slirp4netns", items)
        self.assertIn("libslirp0", items)
        self.assertIn("libgbm1", items)
        self.assertIs(prepare.call_args.kwargs["config"], self.config)
        self.assertEqual(
            prepare.call_args.kwargs["cache_dir"], "/tmp/scholar-fetch-test-cache"
        )

        args = run.call_args.args
        self.assertEqual(Path(args[0][1]).name, "fudan_login.mjs")
        self.assertEqual(args[1]["credentials"], self.credentials)
        self.assertEqual(args[3], ["192.0.2.10", "192.0.2.11"])
        self.assertEqual(args[4], 7.0)
        self.assertEqual(
            Path(args[6]).parts[-4:], ("helper", "usr", "bin", "slirp4netns")
        )
        multiarch = sysconfig.get_config_var("MULTIARCH")
        self.assertIsInstance(multiarch, str)
        self.assertEqual(
            args[5]["LD_LIBRARY_PATH"],
            str(Path(args[2]) / "helper" / "usr" / "lib" / multiarch),
        )
        self.assertNotIn("dummy", " ".join(args[0]))
        self.assertNotIn("secret", " ".join(args[0]))

    def test_provider_requires_slirp_packages_in_current_profile(self):
        ctx = ProviderContext(channel=Mock(), config=self.config)
        with (
            patch.object(fudan, "load_profile", return_value={"packages": {}}),
            patch.object(fudan, "prepare") as prepare,
            patch.object(fudan.fudan_sandbox, "run") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "packages.slirp4netns"):
                FudanProvider()._run_browser(ctx, None)
        prepare.assert_not_called()
        run.assert_not_called()

    def test_provider_preserves_timeout_error(self):
        ctx = ProviderContext(channel=Mock(), config=self.config, timeout=1)
        with (
            patch.object(fudan, "load_profile", return_value=self.profile),
            patch.object(fudan, "prepare"),
            patch.object(
                fudan.fudan_sandbox,
                "run",
                side_effect=sp.TimeoutExpired("node", 1),
            ),
        ):
            with self.assertRaisesRegex(AuthStateError, "超时"):
                FudanProvider()._run_browser(ctx, self.credentials)


if __name__ == "__main__":
    unittest.main()
