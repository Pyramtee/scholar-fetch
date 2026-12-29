"""Offline CLI contract tests."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess as sp
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "scholar-fetch"
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import cli
from scholar_fetch.cli import _error_code
from scholar_fetch.errors import (
    AuthenticationRequired,
    ChecksumMismatch,
    OutputConflict,
)


class CliTests(unittest.TestCase):
    def run_cli(self, *arguments: str) -> sp.CompletedProcess[str]:
        return sp.run(
            [str(APP), *arguments],
            check=False,
            capture_output=True,
            text=True,
        )

    def invoke_main(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", ["scholar-fetch", *arguments]),
            patch.object(cli.os, "umask"),
            patch.object(cli.resource, "setrlimit"),
            patch.object(cli.signal, "signal"),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_version(self):
        result = self.run_cli("--version")
        self.assertEqual(result.returncode, 0)
        self.assertIn("scholar-fetch 0.2.0", result.stdout)

    def test_usage_errors_are_json_and_exit_two(self):
        cases = [
            (["docs", "--unknown", "--json"], "unrecognized arguments"),
            (["--json", "docs", "--unknown"], "unrecognized arguments"),
            (["hf", "download", "--json"], "required"),
            (["batch", "--json"], "required"),
            (["config", "invalid", "--json"], "invalid choice"),
            (
                ["batch", "jobs.json", "--validate", "--apply", "--json"],
                "not allowed",
            ),
        ]
        for arguments, detail in cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data["error"], "UsageError")
                self.assertEqual(data["code"], "usage_error")
                self.assertIn(detail, data["detail"])
                self.assertEqual(result.stderr, "")

    def test_json_stdout_stays_pure_when_run_logs(self):
        def noisy_run(_args):
            print("provider chatter")
            print("debug detail", file=sys.stderr)
            return {"status": "ready"}

        with patch.object(cli, "run", side_effect=noisy_run):
            code, stdout, stderr = self.invoke_main("status", "--json")

        self.assertEqual(code, 0)
        self.assertEqual(stdout, json.dumps({"status": "ready"}) + "\n")
        self.assertIn("provider chatter", stderr)
        self.assertIn("debug detail", stderr)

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

    def test_text_output_for_local_workflows(self):
        cleanup = {
            "dry_run": True,
            "would_remove": [{"path": "/cache/stale"}],
            "removed": [],
            "files": 1,
            "bytes": 2,
        }
        cases = [
            (
                ["quickstart"],
                {
                    "status": "ready",
                    "steps": [
                        {
                            "step": "config",
                            "status": "ready",
                            "command": "scholar-fetch config validate --json",
                            "next_command": "scholar-fetch doctor --service core --json",
                        }
                    ],
                },
                ["Quickstart: ready", "config: ready", "next: scholar-fetch doctor"],
            ),
            (
                ["setup", "--dry-run"],
                {
                    "dry_run": True,
                    "steps": [
                        {
                            "command": "sudo apt install bubblewrap",
                            "tools": ["bwrap"],
                        }
                    ],
                },
                ["sudo apt install bubblewrap -> bwrap"],
            ),
            (
                ["setup", "--apply"],
                {
                    "dry_run": False,
                    "config": "/config/site.json",
                    "runtime": "/cache/runtime",
                    "steps": [],
                },
                ["Configuration: /config/site.json", "HF runtime: /cache/runtime"],
            ),
            (
                ["cache", "info"],
                {
                    "package_cache": {"path": "/cache", "bytes": 1024},
                    "hf_runtime": {"bytes": 2048},
                    "outputs": [{"path": "/output", "bytes": 512}],
                    "total_bytes": 3584,
                },
                ["Cache: /cache", "packages: 1.0 KiB", "total: 3.5 KiB"],
            ),
            (
                ["cache", "prune"],
                cleanup,
                ["Cache prune: dry-run", "/cache/stale", "Files: 1 bytes: 2"],
            ),
            (
                ["jobs", "list", "--root", "/output"],
                {
                    "jobs": [
                        {
                            "task": "task-1",
                            "source": "hf",
                            "file_count": 2,
                            "total_bytes": 10,
                            "manifest_path": "/output/.scholar-fetch/task-1/manifest.json",
                        }
                    ]
                },
                ["task-1 hf 2 files 10.0 B", "manifest.json"],
            ),
            (
                ["jobs", "clean", "--root", "/output"],
                cleanup,
                ["Job cleanup: dry-run", "/cache/stale"],
            ),
            (
                ["hf", "download", "org/repo", "--dry-run"],
                {
                    "dry_run": True,
                    "repo": "org/repo",
                    "commit": "a" * 40,
                    "files": [{"path": "weights.bin", "size": 4096}],
                    "range_plans": [
                        {
                            "path": "weights.bin",
                            "size": 4096,
                            "range_count": 2,
                            "ranges": [
                                {"start": 0, "end": 2047},
                                {"start": 2048, "end": 4095},
                            ],
                        }
                    ],
                },
                ["Range 计划 weights.bin 连接 2 范围 2", "0 - 2047", "2048 - 4095"],
            ),
            (
                ["batch", "jobs.json", "--validate"],
                {
                    "validated": True,
                    "status": "success",
                    "jobs": [
                        {
                            "name": "first",
                            "adapter": "hf",
                            "dest": "/output/first",
                            "status": "validated",
                        }
                    ],
                },
                ["Batch: validated (offline)", "first hf /output/first validated"],
            ),
        ]
        for arguments, data, expected in cases:
            with self.subTest(arguments=arguments):
                with patch.object(cli, "run", return_value=data):
                    code, stdout, stderr = self.invoke_main(*arguments)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(stderr, "")
                for text in expected:
                    self.assertIn(text, stdout)
                self.assertNotIn("{'kind':", stdout)

    def test_doctor_and_status_exit_codes(self):
        cases = [
            (["doctor", "--service", "core", "--json"], "ready", 0),
            (["doctor", "--service", "core", "--json"], "login_required", 3),
            (["doctor", "--service", "core", "--json"], "failed", 3),
            (["status", "--json"], "ready", 0),
            (["status", "--json"], "login_required", 3),
            (["status", "--json"], "failed", 3),
        ]
        for arguments, status, expected_code in cases:
            with self.subTest(arguments=arguments, status=status):
                with patch.object(cli, "run", return_value={"status": status}):
                    code, stdout, stderr = self.invoke_main(*arguments)
                self.assertEqual(code, expected_code, stderr)
                self.assertEqual(json.loads(stdout)["status"], status)
                self.assertEqual(stderr, "")

    def test_auth_required_is_json_and_exits_three(self):
        def require_auth(_args):
            print("provider chatter")
            raise AuthenticationRequired("campus login required")

        with patch.object(cli, "run", side_effect=require_auth):
            code, stdout, stderr = self.invoke_main(
                "hf", "download", "org/repo", "--dry-run", "--json"
            )

        self.assertEqual(code, 3)
        error = json.loads(stdout)
        self.assertEqual(error["code"], "auth_required")
        self.assertEqual(error["detail"], "campus login required")
        self.assertIn("provider chatter", stderr)

    def test_batch_failure_exits_one_and_keeps_json(self):
        data = {
            "status": "failed",
            "dry_run": True,
            "jobs": [{"name": "first", "status": "failed", "error": "boom"}],
        }
        with patch.object(cli, "run", return_value=data):
            code, stdout, stderr = self.invoke_main("batch", "jobs.json", "--json")

        self.assertEqual(code, 1, stderr)
        self.assertEqual(json.loads(stdout), data)
        self.assertEqual(stderr, "")

    def test_completion_stdout_is_raw_script_without_config(self):
        script = "# bash completion for scholar-fetch\ncomplete -F _scholar_fetch scholar-fetch\n"
        with (
            patch.object(
                cli, "load_config", side_effect=AssertionError("completion read config")
            ),
            patch.object(
                cli, "_profile", side_effect=AssertionError("completion read profile")
            ),
            patch("scholar_fetch.completion.generate", return_value=script) as generate,
        ):
            code, stdout, stderr = self.invoke_main("completion", "bash")

        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout, script)
        self.assertEqual(stderr, "")
        generate.assert_called_once_with("bash")

        with (
            patch.object(cli, "load_config", side_effect=AssertionError("config read")),
            patch("scholar_fetch.completion.generate", return_value=script),
        ):
            code, stdout, stderr = self.invoke_main("completion", "bash", "--json")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout), {"shell": "bash", "script": script})
        self.assertEqual(stderr, "")

    def test_json_commands_do_not_prompt(self):
        quickstart_result = {"status": "ready", "steps": []}
        with (
            patch.object(cli, "load_config", return_value={}),
            patch.object(cli, "validate_config"),
            patch(
                "scholar_fetch.quickstart.run", return_value=quickstart_result
            ) as quickstart,
            patch("builtins.input") as prompt,
            patch("getpass.getpass") as password,
        ):
            code, stdout, stderr = self.invoke_main("quickstart", "--json")

        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout), quickstart_result)
        self.assertIs(quickstart.call_args.kwargs["interactive"], False)
        prompt.assert_not_called()
        password.assert_not_called()

        provider = Mock()
        provider.name = "fudan"
        provider.requires_credentials = True
        with (
            patch.object(cli, "load_config", return_value={"campus_provider": "fudan"}),
            patch.object(cli, "validate_config"),
            patch.object(cli, "get_provider", return_value=provider),
            patch.object(cli.auth, "setup") as setup,
            patch("builtins.input") as prompt,
            patch("getpass.getpass") as password,
        ):
            code, stdout, stderr = self.invoke_main("auth", "setup", "--json")

        self.assertEqual(code, 1, stderr)
        self.assertEqual(json.loads(stdout)["code"], "config_error")
        setup.assert_not_called()
        prompt.assert_not_called()
        password.assert_not_called()

    def test_batch_dry_run_never_forwards_allow_login(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            site = root / "site.json"
            site.write_text("{}", encoding="utf-8")
            path = root / "jobs.json"
            defaults = argparse.Namespace(
                debug=False,
                json=False,
                profile=None,
                site=site,
                campus_provider=None,
                portal_url=None,
                quiet=False,
                verbose=False,
            )
            cases = (
                ([], False, True, False),
                (["--dry-run"], False, True, False),
                (["--apply"], False, False, True),
                (["--apply"], True, False, False),
            )
            for flags, job_dry_run, batch_dry_run, allow_login in cases:
                with self.subTest(flags=flags, job_dry_run=job_dry_run):
                    job_args = {
                        "repo": "org/repo",
                        "revision": "main",
                        "connections": "auto",
                        "min_split_size": 1024,
                        "range_retries": 0,
                        "allow_login": True,
                    }
                    if job_dry_run:
                        job_args["dry_run"] = True
                    path.write_text(
                        json.dumps(
                            {
                                "jobs": [
                                    {
                                        "name": "login-job",
                                        "adapter": "hf",
                                        "args": job_args,
                                        "dest": str(root / "output"),
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )
                    args = cli.parser().parse_args(
                        ["batch", str(path), *flags],
                        namespace=argparse.Namespace(**vars(defaults)),
                    )
                    with patch.object(
                        cli, "_execute_job", return_value={"preview": True}
                    ) as execute:
                        data = cli.run(args)
                    self.assertEqual(data["status"], "success")
                    self.assertIs(data["dry_run"], batch_dry_run)
                    executed_job = execute.call_args.args[1]
                    self.assertIs(executed_job["dry_run"], batch_dry_run or job_dry_run)
                    self.assertEqual(executed_job["connections"], 0)
                    self.assertEqual(executed_job["min_split_size"], 1024)
                    self.assertEqual(executed_job["range_retries"], 0)
                    self.assertIs(execute.call_args.kwargs["allow_login"], allow_login)

    def test_typed_errors_map_to_stable_codes(self):
        self.assertEqual(_error_code(ChecksumMismatch("bad")), "checksum_mismatch")
        self.assertEqual(_error_code(OutputConflict("exists")), "output_conflict")

    def test_download_help_documents_explicit_login_and_range_options(self):
        result = self.run_cli("hf", "download", "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--allow-login", result.stdout)
        self.assertIn("--no-login", result.stdout)
        self.assertIn("--connections", result.stdout)
        self.assertIn("--min-split-size", result.stdout)
        self.assertIn("--range-retries", result.stdout)

    def test_download_and_plan_parse_range_options_separately_from_workers(self):
        for action in ("download", "plan"):
            with self.subTest(action=action):
                arguments = [
                    "hf",
                    action,
                    "org/repo",
                    "--connections",
                    "4",
                    "--min-split-size",
                    "1024",
                    "--range-retries",
                    "0",
                    "--max-workers",
                    "2",
                ]
                if action == "plan":
                    arguments.extend(("--output", "plan.json"))
                args = cli.parser().parse_args(arguments)
                self.assertEqual(args.connections, 4)
                self.assertEqual(args.min_split_size, 1024)
                self.assertEqual(args.range_retries, 0)
                self.assertEqual(args.workers, 2)

    def test_multi_connection_guides_are_available_without_config(self):
        for page in ("multi-connection", "multi-connection-zh"):
            with self.subTest(page=page):
                with (
                    patch.object(
                        cli,
                        "load_config",
                        side_effect=AssertionError("guide read config"),
                    ),
                    patch.object(cli.guides, "guide", return_value="guide") as guide,
                ):
                    code, stdout, stderr = self.invoke_main("docs", page)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(stdout, "guide\n")
                guide.assert_called_once_with(page)


if __name__ == "__main__":
    unittest.main()
