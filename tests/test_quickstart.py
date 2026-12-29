"""Offline tests for quickstart orchestration and dependency suggestions."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import quickstart, runtime
from scholar_fetch.errors import ConfigError


class QuickstartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config = {
            "active_profile": "v2",
            "package_host": None,
            "http_timeout": 60,
            "campus_provider": "manual",
            "campus": {},
            "cache_dir": self.base / "cache",
            "config_dir": self.base / "config",
        }
        environment = patch.dict(
            os.environ,
            {
                "SCHOLAR_FETCH_SITE": "",
                "XDG_CONFIG_HOME": str(self.base / "xdg"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    @property
    def site(self) -> Path:
        return self.base / "xdg" / "scholar-fetch" / "site.json"

    def write_site(self) -> Path:
        self.site.parent.mkdir(parents=True)
        self.site.write_text("{}\n", encoding="utf-8")
        return self.site

    def patch_checks(self):
        doctor = patch.object(
            quickstart,
            "_doctor",
            side_effect=lambda service, config, cache: {"status": "ready"},
        )
        status = patch.object(
            quickstart,
            "_status",
            return_value={"provider": "manual", "status": "ready"},
        )
        runtime_status = patch.object(
            runtime,
            "hf_runtime_status",
            return_value={"status": "ready", "prefix": str(self.base / "runtime")},
        )
        dependencies = patch.object(quickstart, "dependency_plan", return_value=[])
        for mocked in (doctor, status, runtime_status, dependencies):
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_ready_run_checks_every_stage_in_order(self):
        self.write_site()
        self.patch_checks()

        result = quickstart.run(self.config, interactive=False)

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["config"], str(self.site))
        self.assertEqual(
            [step["step"] for step in result["steps"]],
            [
                "config",
                "doctor_core",
                "doctor_hf",
                "doctor_gcs",
                "runtime_doctor",
                "status",
            ],
        )
        self.assertTrue(all(step["status"] == "ready" for step in result["steps"]))
        self.assertEqual(
            result["steps"][0]["next_command"],
            "scholar-fetch doctor --service core --json",
        )
        self.assertIsNone(result["steps"][-1]["next_command"])
        self.assertIn("--dry-run --no-login", result["next_command"])

    def test_default_site_path_uses_xdg_not_config_dir(self):
        self.write_site()
        self.patch_checks()

        result = quickstart.run(self.config, interactive=False)

        self.assertEqual(result["config"], str(self.site))
        self.assertNotEqual(self.site, self.config["config_dir"] / "site.json")

    def test_environment_site_path_overrides_xdg_and_config_dir(self):
        environment_site = self.base / "environment.json"
        environment_site.write_text("{}\n", encoding="utf-8")
        self.write_site()
        self.patch_checks()

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(environment_site)}):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(result["config"], str(environment_site))
        self.assertEqual(result["steps"][0]["status"], "ready")

    def test_explicit_site_path_overrides_environment(self):
        explicit_site = self.base / "explicit.json"
        explicit_site.write_text("{}\n", encoding="utf-8")
        environment_site = self.base / "environment.json"
        environment_site.write_text("{}\n", encoding="utf-8")
        self.patch_checks()
        config = dict(self.config, _site_path=str(explicit_site))

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(environment_site)}):
            result = quickstart.run(config, interactive=False)

        self.assertEqual(result["config"], str(explicit_site))
        self.assertEqual(result["steps"][0]["status"], "ready")

    def test_missing_environment_site_is_reported_without_xdg_fallback(self):
        self.write_site()
        missing = self.base / "missing-environment.json"
        self.patch_checks()

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(missing)}):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(result["config"], str(missing))
        self.assertEqual(result["steps"][0]["status"], "missing")
        self.assertIn(str(missing), result["steps"][0]["next_command"])

    def test_missing_config_is_created_only_after_interactive_confirmation(self):
        with (
            patch("builtins.input", return_value="yes") as prompt,
            patch.object(
                quickstart.config_module,
                "config_init",
                return_value=self.site,
            ) as initialize,
            patch.object(
                quickstart.config_module, "load_config", return_value=self.config
            ),
        ):
            self.patch_checks()
            result = quickstart.run(self.config, interactive=True)

        prompt.assert_called_once()
        initialize.assert_called_once_with(self.site)
        self.assertEqual(result["steps"][0]["status"], "created")
        self.assertEqual(result["status"], "ready")

    def test_noninteractive_missing_config_does_not_prompt_or_initialize(self):
        with (
            patch("builtins.input") as prompt,
            patch.object(quickstart.config_module, "config_init") as initialize,
        ):
            self.patch_checks()
            result = quickstart.run(self.config, interactive=False)

        prompt.assert_not_called()
        initialize.assert_not_called()
        config_step = result["steps"][0]
        self.assertEqual(config_step["status"], "missing")
        self.assertIn("config init", config_step["next_command"])
        self.assertEqual(result["status"], "action_required")
        self.assertEqual(result["next_command"], config_step["next_command"])

    def test_declining_interactive_initialization_leaves_file_missing(self):
        with (
            patch("builtins.input", return_value="n"),
            patch.object(quickstart.config_module, "config_init") as initialize,
        ):
            self.patch_checks()
            result = quickstart.run(self.config, interactive=True)

        initialize.assert_not_called()
        self.assertFalse(self.site.exists())
        self.assertEqual(result["steps"][0]["status"], "declined")

    def test_failed_stage_does_not_hide_later_results(self):
        self.write_site()

        def doctor(service, config, cache):
            if service == "core":
                raise ConfigError("missing bwrap")
            if service == "hf":
                return {"status": "login_required"}
            return {"status": "ready"}

        with (
            patch.object(quickstart, "_doctor", side_effect=doctor),
            patch.object(
                quickstart,
                "_status",
                return_value={"provider": "manual", "status": "login_required"},
            ),
            patch.object(
                runtime,
                "hf_runtime_status",
                return_value={"status": "broken", "error": "bad marker"},
            ),
            patch.object(quickstart, "dependency_plan", return_value=[]),
        ):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(len(result["steps"]), 6)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["steps"][1]["status"], "failed")
        self.assertIn("missing bwrap", result["steps"][1]["error"])
        self.assertEqual(
            result["steps"][1]["next_command"], "scholar-fetch setup --dry-run --json"
        )
        self.assertEqual(
            result["steps"][4]["next_command"], "scholar-fetch runtime repair --json"
        )
        self.assertEqual(
            result["steps"][5]["next_command"], "scholar-fetch auth login --json"
        )

    def test_config_initialization_failure_does_not_hide_later_results(self):
        with (
            patch("builtins.input", return_value="yes"),
            patch.object(
                quickstart.config_module,
                "config_init",
                side_effect=ConfigError("cannot create config"),
            ),
        ):
            self.patch_checks()
            result = quickstart.run(self.config, interactive=True)

        self.assertEqual(len(result["steps"]), 6)
        self.assertEqual(result["steps"][0]["status"], "failed")
        self.assertIn("cannot create config", result["steps"][0]["details"]["error"])
        self.assertTrue(all(step["status"] == "ready" for step in result["steps"][1:]))

    def test_runtime_exception_does_not_hide_final_status(self):
        self.write_site()
        with (
            patch.object(
                quickstart,
                "_doctor",
                side_effect=lambda service, config, cache: {"status": "ready"},
            ),
            patch.object(quickstart, "_status", return_value={"status": "ready"}),
            patch.object(
                runtime,
                "hf_runtime_status",
                side_effect=RuntimeError("runtime probe failed"),
            ),
            patch.object(quickstart, "dependency_plan", return_value=[]),
        ):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(len(result["steps"]), 6)
        self.assertEqual(result["steps"][4]["status"], "failed")
        self.assertIn("runtime probe failed", result["steps"][4]["error"])
        self.assertEqual(result["steps"][5]["status"], "ready")

    def test_unexpected_dependency_failure_does_not_hide_later_results(self):
        self.write_site()
        with (
            patch.object(
                quickstart,
                "_doctor",
                side_effect=lambda service, config, cache: {"status": "ready"},
            ),
            patch.object(quickstart, "_status", return_value={"status": "ready"}),
            patch.object(
                runtime,
                "hf_runtime_status",
                return_value={"status": "ready", "prefix": str(self.base / "runtime")},
            ),
            patch.object(
                quickstart,
                "dependency_plan",
                side_effect=RuntimeError("dependency probe failed"),
            ),
        ):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(len(result["steps"]), 6)
        self.assertEqual(result["steps"][1]["status"], "failed")
        self.assertIn("dependency probe failed", result["steps"][1]["error"])
        self.assertTrue(all(step["status"] == "ready" for step in result["steps"][2:]))

    def test_missing_runtime_is_action_required_and_suggests_ensure(self):
        self.write_site()
        with (
            patch.object(
                quickstart,
                "_doctor",
                side_effect=lambda service, config, cache: {"status": "ready"},
            ),
            patch.object(quickstart, "_status", return_value={"status": "ready"}),
            patch.object(
                runtime, "hf_runtime_status", return_value={"status": "missing"}
            ),
            patch.object(quickstart, "dependency_plan", return_value=[]),
        ):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(result["status"], "action_required")
        self.assertEqual(
            result["steps"][4]["next_command"], "scholar-fetch runtime ensure --json"
        )

    def test_hf_doctor_never_creates_a_missing_runtime(self):
        with (
            patch.object(
                runtime, "hf_runtime_status", return_value={"status": "missing"}
            ),
            patch("scholar_fetch.cli.diagnostics") as diagnostics,
            patch.object(runtime, "ensure_hf_runtime") as ensure,
        ):
            with self.assertRaises(quickstart._StepError) as raised:
                quickstart._doctor("hf", self.config)

        diagnostics.assert_not_called()
        ensure.assert_not_called()
        self.assertEqual(raised.exception.status, "action_required")
        self.assertIn("runtime ensure", raised.exception.next_command)

    def test_hf_doctor_rejects_ready_status_without_a_prefix(self):
        with (
            patch.object(
                runtime, "hf_runtime_status", return_value={"status": "ready"}
            ),
            patch("scholar_fetch.cli.diagnostics") as diagnostics,
            patch.object(runtime, "ensure_hf_runtime") as ensure,
        ):
            with self.assertRaises(quickstart._StepError):
                quickstart._doctor("hf", self.config)

        diagnostics.assert_not_called()
        ensure.assert_not_called()

    def test_hf_doctor_uses_verified_prefix_without_mutating_it(self):
        prefix = self.base / "runtime"
        with (
            patch.object(
                runtime,
                "hf_runtime_status",
                return_value={"status": "ready", "prefix": str(prefix)},
            ),
            patch(
                "scholar_fetch.cli.diagnostics", return_value={"tools": {}}
            ) as diagnostics,
            patch.object(
                quickstart,
                "_channel_check",
                return_value={"status": "ready", "sandbox": "ready"},
            ),
            patch.object(runtime, "ensure_hf_runtime") as ensure,
        ):
            result = quickstart._doctor("hf", self.config)

        self.assertEqual(result["status"], "ready")
        self.assertEqual(diagnostics.call_args.args[1]["hf_prefix"], str(prefix))
        ensure.assert_not_called()

    def test_channel_status_does_not_authorize_or_login(self):
        selected = Mock()
        selected.status.return_value = "ready"
        with (
            patch.object(
                quickstart.config_module, "load_profile", return_value={"version": "v2"}
            ),
            patch("scholar_fetch.channel.Channel", return_value=selected),
            patch(
                "scholar_fetch.auth.status",
                return_value={"provider": "manual", "status": "ready"},
            ),
            patch("scholar_fetch.auth.authorize") as authorize,
        ):
            result = quickstart._channel_check("hf", self.config, test=True)

        self.assertEqual(result["status"], "ready")
        selected.run.assert_called_once_with("test")
        selected.activate.assert_called_once_with()
        authorize.assert_not_called()

    def test_existing_invalid_file_fails_the_config_stage(self):
        self.site.parent.mkdir(parents=True)
        self.site.write_text("{broken", encoding="utf-8")
        self.patch_checks()

        result = quickstart.run(self.config, interactive=False)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["steps"][0]["status"], "failed")
        self.assertIn("config", result["steps"][0]["command"])

    def test_step_specific_remediation_is_preserved(self):
        self.write_site()

        def doctor(service, config, cache):
            if service == "hf":
                raise quickstart._StepError(
                    "runtime missing",
                    "scholar-fetch runtime ensure --json",
                    "action_required",
                )
            return {"status": "ready"}

        with (
            patch.object(quickstart, "_doctor", side_effect=doctor),
            patch.object(quickstart, "_status", return_value={"status": "ready"}),
            patch.object(
                runtime, "hf_runtime_status", return_value={"status": "missing"}
            ),
            patch.object(quickstart, "dependency_plan", return_value=[]),
        ):
            result = quickstart.run(self.config, interactive=False)

        self.assertEqual(
            result["steps"][2]["next_command"],
            "scholar-fetch runtime ensure --json",
        )

    def test_invalid_configuration_returns_a_config_failure_without_prompting(self):
        invalid = dict(self.config)
        invalid["http_timeout"] = 0
        with patch("builtins.input") as prompt:
            result = quickstart.run(invalid, interactive=True)

        prompt.assert_not_called()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["steps"]), 1)
        self.assertEqual(result["steps"][0]["status"], "invalid")


class DependencyPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config = {
            "active_profile": "v2",
            "package_host": None,
            "http_timeout": 60,
            "campus_provider": "manual",
            "campus": {},
            "cache_dir": self.base / "cache",
            "config_dir": self.base / "config",
        }

    def plan(self, distro: str, missing: set[str]) -> list[dict]:
        with (
            patch.object(quickstart.platform, "system", return_value="Linux"),
            patch.object(
                quickstart.platform,
                "freedesktop_os_release",
                return_value={"ID": distro},
            ),
            patch.object(
                quickstart,
                "_tool_available",
                side_effect=lambda tool, config: tool not in missing,
            ),
        ):
            return quickstart.dependency_plan(self.config)

    def test_package_manager_commands_for_supported_distributions(self):
        expected = {
            "ubuntu": ("apt", "sudo apt install bubblewrap"),
            "fedora": ("dnf", "sudo dnf install bubblewrap"),
            "arch": ("pacman", "sudo pacman -S bubblewrap"),
            "opensuse-tumbleweed": ("zypper", "sudo zypper install bubblewrap"),
        }
        for distro, (manager, command) in expected.items():
            with self.subTest(distro=distro):
                plan = self.plan(distro, {"bwrap", "nft"})
                self.assertEqual([item["manager"] for item in plan], [manager, manager])
                self.assertEqual(
                    [item["command"] for item in plan],
                    [command, command.replace("bubblewrap", "nftables")],
                )
                self.assertEqual(plan[0]["tools"], ["bwrap"])

    def test_no_missing_tools_returns_empty_plan(self):
        with (
            patch.object(quickstart, "_tool_available", return_value=True),
            patch.object(quickstart, "_manager_for_platform") as manager,
        ):
            self.assertEqual(quickstart.dependency_plan(self.config), [])
        manager.assert_not_called()

    def test_invalid_configured_tool_path_is_reported_missing(self):
        self.config["bwrap"] = str(self.base / "missing-bwrap")
        with (
            patch.object(quickstart.platform, "system", return_value="Linux"),
            patch.object(
                quickstart.platform,
                "freedesktop_os_release",
                return_value={"ID": "debian"},
            ),
            patch.object(
                quickstart.shutil,
                "which",
                side_effect=lambda name, path: f"/usr/bin/{name}",
            ),
        ):
            plan = quickstart.dependency_plan(self.config)

        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["package"], "bubblewrap")
        self.assertEqual(plan[0]["tools"], ["bwrap"])

    def test_automatic_provider_tools_are_included(self):
        self.config["campus_provider"] = "fudan"
        provider = Mock()
        provider.required_tools = ("node", "chromium")
        with (
            patch("scholar_fetch.campus.get_provider", return_value=provider),
            patch.object(
                quickstart,
                "_tool_available",
                side_effect=lambda tool, config: tool not in {"node", "chromium"},
            ),
            patch.object(quickstart, "_manager_for_platform", return_value="apt"),
        ):
            plan = quickstart.dependency_plan(self.config)

        self.assertEqual({item["package"] for item in plan}, {"nodejs", "chromium"})

    def test_unsupported_platform_raises_config_error(self):
        with (
            patch.object(quickstart.platform, "system", return_value="Darwin"),
            patch.object(
                quickstart,
                "_tool_available",
                return_value=False,
            ),
        ):
            with self.assertRaises(ConfigError):
                quickstart.dependency_plan(self.config)

    def test_dependency_plan_never_executes_commands(self):
        with (
            patch("subprocess.run") as run,
            patch.object(quickstart, "_manager_for_platform", return_value="apt"),
            patch.object(quickstart, "_tool_available", return_value=False),
        ):
            plan = quickstart.dependency_plan(self.config)

        self.assertTrue(plan)
        self.assertTrue(all(item["command"].startswith("sudo ") for item in plan))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
