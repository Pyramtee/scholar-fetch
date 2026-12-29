"""Offline tests for campus credential setup and logout orchestration."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import auth


class AuthCredentialTests(unittest.TestCase):
    def test_manual_setup_and_logout_do_not_use_credentials(self):
        config = {"campus_provider": "manual"}
        self.assertEqual(auth.setup(config)["status"], "not_required")
        self.assertEqual(auth.logout(config)["status"], "not_required")

    def test_credential_free_provider_skips_backend_and_prompts(self):
        provider = Mock()
        provider.name = "external"
        provider.requires_credentials = False
        config = {"campus_provider": "external"}
        with (
            patch.object(auth, "get_provider", return_value=provider),
            patch.object(auth.credentials, "setup_backend") as setup,
            patch.object(auth.credentials, "store_credentials") as store,
            patch("builtins.input") as account,
            patch("getpass.getpass") as password,
        ):
            result = auth.setup(config, backend="not-a-backend")

        self.assertEqual(result["status"], "not_required")
        setup.assert_not_called()
        store.assert_not_called()
        account.assert_not_called()
        password.assert_not_called()

    def test_credential_free_provider_logout_skips_backend_but_runs_hook(self):
        provider = Mock()
        provider.name = "external"
        provider.requires_credentials = False
        config = {"campus_provider": "external"}
        with (
            patch.object(auth, "get_provider", return_value=provider),
            patch.object(auth.credentials, "delete_credentials") as delete,
        ):
            result = auth.logout(config, backend="not-a-backend")

        self.assertEqual(result["status"], "not_required")
        delete.assert_not_called()
        provider.logout.assert_called_once_with(config)

    def test_automatic_setup_stores_without_echoing_password(self):
        config = {"campus_provider": "fudan"}
        with (
            patch("builtins.input", return_value="alice") as account,
            patch("getpass.getpass", return_value="secret") as password,
            patch.object(auth.credentials, "store_credentials") as store,
            patch.object(
                auth.credentials,
                "credential_backend_status",
                return_value={"backend": "keyring", "available": True},
            ),
        ):
            result = auth.setup(config)
        self.assertEqual(result["status"], "stored")
        account.assert_called_once()
        password.assert_called_once()
        store.assert_called_once_with("fudan", "alice", "secret", config)

    def test_automatic_logout_deletes_provider_credentials(self):
        config = {"campus_provider": "fudan"}
        with patch.object(auth.credentials, "delete_credentials") as delete:
            result = auth.logout(config)
        self.assertEqual(result["status"], "logged_out")
        delete.assert_called_once_with("fudan", config)

    def test_automatic_logout_forwards_backend_override(self):
        config = {"campus_provider": "fudan"}
        with patch.object(auth.credentials, "delete_credentials") as delete:
            result = auth.logout(config, backend="secret-tool")
        self.assertEqual(result["status"], "logged_out")
        delete.assert_called_once_with("fudan", config, backend="secret-tool")


if __name__ == "__main__":
    unittest.main()
