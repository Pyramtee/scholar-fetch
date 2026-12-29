"""Offline tests for campus credential setup and logout orchestration."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import auth


class AuthCredentialTests(unittest.TestCase):
    def test_manual_setup_and_logout_do_not_use_credentials(self):
        config = {"campus_provider": "manual"}
        self.assertEqual(auth.setup(config)["status"], "not_required")
        self.assertEqual(auth.logout(config)["status"], "not_required")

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


if __name__ == "__main__":
    unittest.main()
