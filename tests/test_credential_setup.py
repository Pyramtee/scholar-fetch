"""Offline tests for credential backend guidance and auth setup preflight."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import auth, credentials  # noqa: E402
from scholar_fetch.errors import ConfigError  # noqa: E402

ACCOUNT = "dummy-account"
TEST_VALUE = "dummy-password-not-real"


def config_for(directory: Path, **updates) -> dict:
    config = {
        "config_dir": directory / "config",
        "credential_store": "auto",
        "credential_file": None,
        "campus": {},
    }
    config.update(updates)
    return config


class BackendGuidanceTests(unittest.TestCase):
    def test_auto_unavailable_hints_never_suggest_plaintext_fallback(self):
        config = config_for(Path("/unused"))
        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials, "_secret_tool_path", return_value=None),
        ):
            hints = credentials.backend_install_hints(config)

        self.assertFalse(hints["available"])
        self.assertIsNone(hints["selected"])
        self.assertIn("pip install -e", hints["install_hints"]["keyring"]["command"])
        self.assertIn("[auth]", hints["install_hints"]["keyring"]["command"])
        self.assertTrue(hints["install_hints"]["secret-tool"]["commands"])
        self.assertIn("不会回退到明文文件", hints["recommendation"])
        self.assertNotIn("file", hints["recommendation"])

    def test_require_backend_returns_selected_status(self):
        config = config_for(Path("/unused"), credential_store="keyring")
        with patch.object(credentials, "_python_keyring", return_value=Mock()):
            result = credentials.require_backend(config)
        self.assertTrue(result["available"])
        self.assertEqual(result["selected"], "keyring")
        self.assertEqual(result["backend"], "keyring")

    def test_require_backend_auto_failure_is_actionable(self):
        config = config_for(Path("/unused"))
        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials, "_secret_tool_path", return_value=None),
        ):
            with self.assertRaises(ConfigError) as raised:
                credentials.require_backend(config)
        message = str(raised.exception)
        self.assertIn("不会回退到明文文件", message)
        self.assertIn("keyring", message)
        self.assertIn("secret-tool", message)

    def test_setup_backend_auto_selects_secret_tool(self):
        config = config_for(Path("/unused"))
        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(
                credentials, "_secret_tool_path", return_value="/mock/secret-tool"
            ),
        ):
            result = credentials.setup_backend(config)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selected"], "secret-tool")
        self.assertTrue(result["available"])

    def test_setup_backend_supports_secret_tool_override_and_persisted_store(self):
        cases = (
            (
                config_for(Path("/unused"), credential_store="file"),
                "secret-tool",
                "argument",
            ),
            (
                config_for(Path("/unused"), credential_store="secret-tool"),
                None,
                "config",
            ),
            (
                config_for(
                    Path("/unused"),
                    credential_store="file",
                    campus={"credential_store": "secret-tool"},
                ),
                None,
                "campus",
            ),
        )
        for config, backend, source in cases:
            with self.subTest(source=source):
                with (
                    patch.object(credentials, "_python_keyring") as keyring,
                    patch.object(
                        credentials,
                        "_secret_tool_path",
                        return_value="/mock/secret-tool",
                    ),
                ):
                    result = credentials.setup_backend(config, backend)
                self.assertEqual(result["backend"], "secret-tool")
                self.assertEqual(result["selected"], "secret-tool")
                self.assertEqual(result["source"], source)
                keyring.assert_not_called()

        config = config_for(Path("/unused"), credential_store="secret-tool")
        with (
            patch.object(credentials, "_python_keyring") as keyring,
            patch.object(credentials, "_secret_tool_path", return_value=None),
            patch.object(credentials, "read_credentials_file") as read_file,
        ):
            with self.assertRaisesRegex(ConfigError, "secret-tool"):
                credentials.setup_backend(config)
        keyring.assert_not_called()
        read_file.assert_not_called()

    def test_setup_backend_rejects_invalid_override(self):
        with self.assertRaisesRegex(ConfigError, "backend"):
            credentials.setup_backend(config_for(Path("/unused")), "plaintext")

    def test_auto_failure_does_not_touch_existing_plaintext_file(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        directory.chmod(0o700)
        credential_file = directory / "uis.json"
        payload = json.dumps({"account": "dummy", "password": "not-real"})
        credential_file.write_text(payload, encoding="utf-8")
        credential_file.chmod(0o700)
        config = config_for(directory, credential_file=credential_file)

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials, "_secret_tool_path", return_value=None),
        ):
            with self.assertRaises(ConfigError):
                credentials.setup_backend(config)

        self.assertEqual(credential_file.read_text(encoding="utf-8"), payload)


class SecretToolPersistenceTests(unittest.TestCase):
    def test_secret_tool_round_trip_persists_without_plaintext_file(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        config = config_for(directory, credential_store="secret-tool")
        stored: dict[tuple[str, ...], str] = {}

        def run(command, **kwargs):
            operation = command[1]
            attributes = tuple(command[command.index("service") :])
            if operation == "store":
                stored[attributes] = kwargs["input"]
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if operation == "lookup":
                payload = stored.get(attributes)
                if payload is None:
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout=payload + "\n", stderr="")
            if operation == "clear":
                stored.pop(attributes, None)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected secret-tool operation: {operation}")

        with (
            patch.object(credentials, "_python_keyring") as keyring,
            patch.object(
                credentials, "_secret_tool_path", return_value="/mock/secret-tool"
            ),
            patch.object(credentials.sp, "run", side_effect=run),
        ):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)
            loaded = credentials.load_credentials("fudan", config)
            credentials.delete_credentials("fudan", config)
            with self.assertRaisesRegex(ConfigError, "未保存"):
                credentials.load_credentials("fudan", config)

        self.assertEqual(loaded, {"account": ACCOUNT, "password": TEST_VALUE})
        self.assertEqual(stored, {})
        self.assertFalse((config["config_dir"] / "uis.json").exists())
        keyring.assert_not_called()

    def test_payload_size_boundary_is_enforced_before_backend_access(self):
        config = config_for(Path("/unused"), credential_store="secret-tool")
        overhead = len(credentials._encode_payload(ACCOUNT, "").encode("utf-8"))
        password = "x" * (credentials._MAX_CREDENTIAL_BYTES - overhead)
        self.assertEqual(
            len(credentials._encode_payload(ACCOUNT, password).encode("utf-8")),
            credentials._MAX_CREDENTIAL_BYTES,
        )

        with (
            patch.object(
                credentials, "_secret_tool_path", return_value="/mock/secret-tool"
            ),
            patch.object(
                credentials.sp,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
            ) as run,
        ):
            credentials.store_credentials("fudan", ACCOUNT, password, config)
            with self.assertRaisesRegex(ConfigError, "载荷过大"):
                credentials.store_credentials("fudan", ACCOUNT, password + "x", config)

        run.assert_called_once()

    def test_config_backend_override_is_used_for_status_and_storage(self):
        config = config_for(
            Path("/unused"),
            credential_store="file",
            _credential_backend="secret-tool",
        )
        with (
            patch.object(credentials, "_python_keyring") as keyring,
            patch.object(
                credentials, "_secret_tool_path", return_value="/mock/secret-tool"
            ),
            patch.object(
                credentials.sp,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
            ) as run,
        ):
            status = credentials.credential_backend_status(config)
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)

        self.assertEqual(status["backend"], "secret-tool")
        self.assertEqual(status["selected"], "secret-tool")
        self.assertEqual(status["source"], "argument")
        run.assert_called_once()
        keyring.assert_not_called()

    def test_explicit_backend_argument_overrides_config_override(self):
        config = config_for(
            Path("/unused"),
            credential_store="file",
            _credential_backend="secret-tool",
        )
        module = Mock()
        module.get_keyring.return_value = SimpleNamespace()
        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials, "_secret_tool_path") as secret_tool,
            patch.object(credentials.sp, "run") as run,
        ):
            status = credentials.credential_backend_status(config, backend="keyring")
            credentials.store_credentials(
                "fudan", ACCOUNT, TEST_VALUE, config, backend="keyring"
            )

        self.assertEqual(status["backend"], "keyring")
        self.assertEqual(status["selected"], "keyring")
        module.set_password.assert_called_once()
        secret_tool.assert_not_called()
        run.assert_not_called()

    def test_auto_unavailable_never_invokes_file_backend(self):
        config = config_for(Path("/unused"), credential_file=Path("/unused/uis.json"))
        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials, "_secret_tool_path", return_value=None),
            patch.object(credentials, "_file_operation") as file_operation,
        ):
            for operation in ("load", "store", "delete"):
                with self.subTest(operation=operation):
                    with self.assertRaises(ConfigError):
                        if operation == "load":
                            credentials.load_credentials("fudan", config)
                        elif operation == "store":
                            credentials.store_credentials(
                                "fudan", ACCOUNT, TEST_VALUE, config
                            )
                        else:
                            credentials.delete_credentials("fudan", config)

        file_operation.assert_not_called()


class AuthSetupBackendTests(unittest.TestCase):
    def test_manual_setup_with_backend_still_requires_no_credentials(self):
        with patch.object(credentials, "setup_backend") as setup:
            result = auth.setup({"campus_provider": "manual"}, backend="keyring")
        self.assertEqual(result["status"], "not_required")
        setup.assert_not_called()

    def test_automatic_setup_preflights_requested_backend(self):
        config = {"campus_provider": "fudan"}
        backend_info = {"backend": "keyring", "selected": "keyring", "available": True}
        with (
            patch.object(
                credentials, "setup_backend", return_value=backend_info
            ) as setup,
            patch("builtins.input", return_value="alice") as account,
            patch("getpass.getpass", return_value="secret") as password,
            patch.object(credentials, "store_credentials") as store,
        ):
            result = auth.setup(config, backend="keyring")

        self.assertEqual(result["status"], "stored")
        self.assertEqual(result["backend"], backend_info)
        setup.assert_called_once_with(config, "keyring")
        account.assert_called_once()
        password.assert_called_once()
        store.assert_called_once_with(
            "fudan", "alice", "secret", config, backend="keyring"
        )

    def test_setup_backend_failure_prevents_prompts_and_storage(self):
        config = {"campus_provider": "fudan"}
        with (
            patch.object(
                credentials,
                "setup_backend",
                side_effect=ConfigError("请安装 keyring 或 secret-tool"),
            ),
            patch("builtins.input") as account,
            patch("getpass.getpass") as password,
            patch.object(credentials, "store_credentials") as store,
        ):
            with self.assertRaisesRegex(ConfigError, "keyring"):
                auth.setup(config, backend="auto")
        account.assert_not_called()
        password.assert_not_called()
        store.assert_not_called()

    def test_default_setup_keeps_existing_store_call_shape(self):
        config = {"campus_provider": "fudan"}
        with (
            patch.object(
                credentials,
                "setup_backend",
                return_value={"backend": "auto", "available": True},
            ),
            patch("builtins.input", return_value="alice"),
            patch("getpass.getpass", return_value="secret"),
            patch.object(credentials, "store_credentials") as store,
        ):
            auth.setup(config)
        store.assert_called_once_with("fudan", "alice", "secret", config)


if __name__ == "__main__":
    unittest.main()
