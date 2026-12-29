"""Offline tests for campus providers; no network or real browser is used."""

from __future__ import annotations

import io
import json
import subprocess as sp
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.campus import (  # noqa: E402
    FudanProvider,
    ManualProvider,
    ProviderContext,
    get_provider,
    list_providers,
)
from scholar_fetch.campus import fudan, manual  # noqa: E402
from scholar_fetch.errors import (  # noqa: E402
    AuthStateError,
    AuthenticationRequired,
    ConfigError,
)


class CampusTests(unittest.TestCase):
    def test_manual_without_portal(self):
        channel = Mock()
        provider = ManualProvider()
        ctx = ProviderContext(channel=channel, config={"campus": {}})

        result = provider.login(ctx)

        self.assertEqual(result["state"], "portal_required")
        self.assertIn("portal_url", result["message"])
        self.assertEqual(
            provider.inspect(ctx),
            {
                "provider": "manual",
                "portal_url": None,
                "portal_configured": False,
            },
        )
        channel.status.assert_not_called()

    def test_manual_ready_does_not_open_browser(self):
        channel = Mock()
        channel.status.return_value = "ready"
        ctx = ProviderContext(
            channel=channel,
            config={"campus": {"portal_url": "https://campus.example/"}},
        )

        with patch.object(manual.webbrowser, "open") as browser:
            self.assertEqual(ManualProvider().status(ctx), "ready")
            browser.assert_not_called()

    def test_manual_waits_for_authentication_and_returns_url_on_headless_failure(self):
        channel = Mock()
        channel.status.side_effect = [
            AuthenticationRequired("authentication required"),
            "login_required",
            "ready",
        ]
        portal = "https://campus.example/login"
        ctx = ProviderContext(
            channel=channel,
            config={"campus": {"portal_url": portal}},
            timeout=10,
        )
        stderr = io.StringIO()

        with (
            patch.object(
                manual.webbrowser,
                "open",
                side_effect=manual.webbrowser.Error("headless"),
            ) as browser,
            patch.object(manual.time, "sleep") as sleep,
            redirect_stderr(stderr),
        ):
            result = ManualProvider().login(ctx)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["portal_url"], portal)
        browser.assert_called_once_with(portal)
        self.assertEqual(channel.status.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn(portal, stderr.getvalue())
        self.assertIn("无法自动打开浏览器", stderr.getvalue())

    def test_fudan_requires_a_verified_auth_endpoint(self):
        channel = Mock()
        channel.status.side_effect = AuthenticationRequired("intercepted")
        channel.check_auth_endpoint.return_value = False
        provider = FudanProvider()
        ctx = ProviderContext(channel=channel, config={"campus": {}})

        self.assertEqual(provider.status(ctx), "unsupported")
        channel.check_auth_endpoint.assert_called_once_with("xsrz.fudan.edu.cn")
        with patch.object(fudan, "read_credentials") as read_credentials:
            with self.assertRaises(AuthStateError):
                provider.login(ctx)
            read_credentials.assert_not_called()

    def test_fudan_reports_login_required_after_endpoint_verification(self):
        channel = Mock()
        channel.status.side_effect = AuthenticationRequired("intercepted")
        channel.check_auth_endpoint.return_value = True
        ctx = ProviderContext(channel=channel, config={"campus": {}})

        self.assertEqual(FudanProvider().status(ctx), "login_required")
        channel.check_auth_endpoint.assert_called_once_with("xsrz.fudan.edu.cn")


class FudanBrowserTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.credentials = self.directory / "uis.json"
        self.credentials.write_text(
            json.dumps({"account": "dummy", "password": "not-a-real-password"})
        )
        self.credentials.chmod(0o700)
        self.config = {
            "cache_dir": str(self.directory / "cache"),
            "campus": {
                "portal_ip": "192.0.2.10",
                "idp_ip": "192.0.2.11",
                "credentials_file": str(self.credentials),
                "node": "/usr/bin/node",
                "chromium": "/usr/bin/chromium",
            },
        }

    def test_fudan_login_runs_only_after_endpoint_check(self):
        channel = Mock()
        channel.status.side_effect = [AuthenticationRequired("intercepted"), "ready"]
        channel.check_auth_endpoint.return_value = True
        ctx = ProviderContext(channel=channel, config=self.config)
        payload = (json.dumps({"state": "success", "submitted": True}).encode(), b"")
        profile = {"packages": {"slirp4netns": {}, "libslirp0": {}}}
        self.config["profile_reference"] = "candidate"

        with (
            patch.object(fudan, "prepare") as prepare,
            patch.object(fudan, "load_profile", return_value=profile) as load_profile,
            patch.object(
                fudan.credentials,
                "load_credentials",
                return_value={"account": "dummy", "password": "not-a-real-password"},
            ) as load_credentials,
            patch.object(
                fudan.fudan_sandbox, "run", return_value=payload
            ) as sandbox_run,
            patch.object(fudan.time, "sleep"),
        ):
            result = FudanProvider().login(ctx)

        self.assertEqual(result["state"], "success")
        channel.check_auth_endpoint.assert_called_once_with("xsrz.fudan.edu.cn")
        prepare.assert_called_once()
        load_profile.assert_called_once_with("candidate", config=self.config)
        load_credentials.assert_called_once_with("fudan", self.config)
        self.assertIs(prepare.call_args.kwargs["config"], self.config)
        self.assertEqual(
            prepare.call_args.kwargs["cache_dir"], self.config["cache_dir"]
        )
        sandbox_run.assert_called_once()
        command = sandbox_run.call_args.args[0]
        options = sandbox_run.call_args.args[1]
        self.assertEqual(Path(command[1]).name, "fudan_login.mjs")
        self.assertNotIn("dummy", " ".join(command))
        self.assertNotIn("not-a-real-password", " ".join(command))
        self.assertEqual(options["credentials"]["account"], "dummy")
        self.assertEqual(options["portal"], "192.0.2.10")
        self.assertEqual(options["idp"], "192.0.2.11")
        self.assertEqual(sandbox_run.call_args.args[3], ["192.0.2.10", "192.0.2.11"])
        self.assertIn("LD_LIBRARY_PATH", sandbox_run.call_args.args[5])

    def test_fudan_inspect_does_not_read_credentials(self):
        channel = Mock()
        config = {
            "campus": {
                key: value
                for key, value in self.config["campus"].items()
                if key != "credentials_file"
            }
        }
        ctx = ProviderContext(channel=channel, config=config)
        payload = (
            json.dumps({"state": "form_ready", "submitted": False}).encode(),
            b"",
        )

        with (
            patch.object(fudan, "prepare"),
            patch.object(
                fudan.fudan_sandbox, "run", return_value=payload
            ) as sandbox_run,
            patch.object(fudan.credentials, "load_credentials") as load_credentials,
        ):
            result = FudanProvider().inspect(ctx)

        self.assertEqual(result["provider"], "fudan")
        self.assertEqual(result["state"], "form_ready")
        load_credentials.assert_not_called()
        options = sandbox_run.call_args.args[1]
        self.assertNotIn("credentials", options)
        channel.status.assert_not_called()

    def test_fudan_timeout_is_reported(self):
        channel = Mock()
        channel.status.side_effect = AuthenticationRequired("intercepted")
        channel.check_auth_endpoint.return_value = True
        ctx = ProviderContext(channel=channel, config=self.config, timeout=1)

        with (
            patch.object(fudan, "prepare"),
            patch.object(
                fudan.credentials,
                "load_credentials",
                return_value={"account": "dummy", "password": "not-a-real-password"},
            ),
            patch.object(
                fudan.fudan_sandbox,
                "run",
                side_effect=sp.TimeoutExpired(cmd="node", timeout=1),
            ),
        ):
            with self.assertRaisesRegex(AuthStateError, "超时"):
                FudanProvider().login(ctx)


class RegistryTests(unittest.TestCase):
    def test_registry(self):
        self.assertIsInstance(get_provider("manual"), ManualProvider)
        self.assertIsInstance(get_provider("fudan"), FudanProvider)
        self.assertEqual(set(list_providers()), {"manual", "fudan"})
        self.assertEqual(FudanProvider.required_tools, ("node", "chromium"))

    def test_unknown_provider(self):
        with self.assertRaises(ConfigError):
            get_provider("unknown")


if __name__ == "__main__":
    unittest.main()
