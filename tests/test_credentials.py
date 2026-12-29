"""Offline tests for campus credential backends; no real secrets are used."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import credentials  # noqa: E402
from scholar_fetch.errors import ConfigError  # noqa: E402

ACCOUNT = "dummy-account"
# Synthetic fixtures only; a neutral name avoids classifying test writes as secrets.
TEST_VALUE = "dummy-password-not-real"
PAYLOAD = json.dumps(
    {"account": ACCOUNT, "password": TEST_VALUE},
    ensure_ascii=False,
    separators=(",", ":"),
)
SERVICE = "scholar-fetch:campus:fudan"


def config_for(directory: Path, **updates) -> dict:
    config = {
        "config_dir": directory / "config",
        "credential_store": "auto",
        "credential_file": None,
        "campus": {},
    }
    config.update(updates)
    return config


def fake_keyring() -> Mock:
    module = Mock()
    module.get_keyring.return_value = SimpleNamespace()
    return module


def process_result(returncode=0, stdout="", stderr="") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class KeyringTests(unittest.TestCase):
    def test_auto_prefers_keyring_and_uses_required_schema(self):
        module = fake_keyring()
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials.shutil, "which", return_value=None),
            patch.object(credentials.sp, "run") as run,
        ):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)
            module.get_password.return_value = PAYLOAD
            loaded = credentials.load_credentials("fudan", config)
            credentials.delete_credentials("fudan", config)

        self.assertEqual(loaded, {"account": ACCOUNT, "password": TEST_VALUE})
        module.set_password.assert_called_once_with(SERVICE, "credentials", PAYLOAD)
        module.get_password.assert_called_once_with(SERVICE, "credentials")
        module.delete_password.assert_called_once_with(SERVICE, "credentials")
        run.assert_not_called()

    def test_auto_falls_back_to_secret_tool_when_keyring_is_unavailable(self):
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(
                credentials.sp,
                "run",
                return_value=process_result(stdout=PAYLOAD),
            ) as run,
        ):
            status = credentials.credential_backend_status(config)
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)
            loaded = credentials.load_credentials("fudan", config)
            credentials.delete_credentials("fudan", config)

        self.assertEqual(status["selected"], "secret-tool")
        self.assertTrue(status["available"])
        self.assertEqual(loaded, {"account": ACCOUNT, "password": TEST_VALUE})
        self.assertEqual(run.call_count, 3)
        store_command = run.call_args_list[0].args[0]
        self.assertEqual(
            store_command,
            [
                "/mock/secret-tool",
                "store",
                f"--label={SERVICE}",
                "service",
                SERVICE,
                "username",
                "credentials",
            ],
        )
        self.assertEqual(run.call_args_list[0].kwargs["input"], PAYLOAD)
        self.assertEqual(
            run.call_args_list[1].args[0],
            [
                "/mock/secret-tool",
                "lookup",
                "service",
                SERVICE,
                "username",
                "credentials",
            ],
        )
        self.assertEqual(
            run.call_args_list[2].args[0],
            [
                "/mock/secret-tool",
                "clear",
                "service",
                SERVICE,
                "username",
                "credentials",
            ],
        )
        self.assertIsNone(run.call_args_list[2].kwargs["input"])

    def test_auto_falls_back_after_keyring_operation_failure(self):
        module = fake_keyring()
        module.set_password.side_effect = RuntimeError(TEST_VALUE)
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(credentials.sp, "run", return_value=process_result()) as run,
        ):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)

        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["input"], PAYLOAD)

    def test_explicit_keyring_does_not_fall_back(self):
        module = fake_keyring()
        module.set_password.side_effect = RuntimeError(TEST_VALUE)
        config = config_for(Path("/unused"), credential_store="keyring")

        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials.shutil, "which") as which,
            patch.object(credentials.sp, "run") as run,
        ):
            with self.assertRaises(ConfigError) as raised:
                credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)

        self.assertNotIn(TEST_VALUE, str(raised.exception))
        which.assert_not_called()
        run.assert_not_called()

    def test_explicit_keyring_unavailable_does_not_try_secret_tool(self):
        config = config_for(Path("/unused"), credential_store="keyring")

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which") as which,
        ):
            status = credentials.credential_backend_status(config)
            self.assertIsNone(status["selected"])
            self.assertFalse(status["available"])
            with self.assertRaisesRegex(ConfigError, "keyring"):
                credentials.load_credentials("fudan", config)

        which.assert_not_called()

    def test_missing_keyring_entry_does_not_try_secret_tool(self):
        module = fake_keyring()
        module.get_password.return_value = None
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(credentials.sp, "run") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "未保存"):
                credentials.load_credentials("fudan", config)

        run.assert_not_called()

    def test_malformed_keyring_payload_does_not_leak_values(self):
        module = fake_keyring()
        module.get_password.return_value = '{"account":"dummy","password":"SECRET"'
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials.shutil, "which", return_value=None),
        ):
            with self.assertRaises(ConfigError) as raised:
                credentials.load_credentials("fudan", config)

        self.assertNotIn("SECRET", str(raised.exception))

    def test_optional_account_is_a_consistency_check(self):
        module = fake_keyring()
        module.get_password.return_value = PAYLOAD
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "keyring", module),
            patch.object(credentials.shutil, "which", return_value=None),
        ):
            self.assertEqual(
                credentials.load_credentials("fudan", config, ACCOUNT),
                {"account": ACCOUNT, "password": TEST_VALUE},
            )
            with self.assertRaisesRegex(ConfigError, "不一致"):
                credentials.load_credentials("fudan", config, "other-account")
            with self.assertRaisesRegex(ConfigError, "不一致"):
                credentials.delete_credentials("fudan", config, "other-account")

        module.delete_password.assert_not_called()


class SecretToolTests(unittest.TestCase):
    def test_store_keeps_payload_off_command_line(self):
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(credentials.sp, "run", return_value=process_result()) as run,
        ):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)

        command = run.call_args.args[0]
        self.assertNotIn(ACCOUNT, " ".join(command))
        self.assertNotIn(TEST_VALUE, " ".join(command))
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), json.loads(PAYLOAD))
        self.assertEqual(run.call_args.kwargs["stdout"], credentials.sp.PIPE)
        self.assertEqual(run.call_args.kwargs["stderr"], credentials.sp.PIPE)
        self.assertFalse(run.call_args.kwargs["check"])
        self.assertTrue(run.call_args.kwargs["start_new_session"])

    def test_lookup_missing_entry_is_reported_as_not_saved(self):
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(
                credentials.sp, "run", return_value=process_result(returncode=1)
            ),
        ):
            with self.assertRaisesRegex(ConfigError, "未保存"):
                credentials.load_credentials("fudan", config)

    def test_secret_tool_errors_never_include_output(self):
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(
                credentials.sp,
                "run",
                return_value=process_result(
                    returncode=2, stdout=PAYLOAD, stderr=TEST_VALUE
                ),
            ),
        ):
            with self.assertRaises(ConfigError) as raised:
                credentials.load_credentials("fudan", config)

        self.assertNotIn(ACCOUNT, str(raised.exception))
        self.assertNotIn(TEST_VALUE, str(raised.exception))

    def test_clear_missing_entry_is_idempotent(self):
        config = config_for(Path("/unused"))

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value="/mock/secret-tool"),
            patch.object(
                credentials.sp, "run", return_value=process_result(returncode=1)
            ),
        ):
            credentials.delete_credentials("fudan", config)


class AutoAndNoneTests(unittest.TestCase):
    def test_auto_unavailable_raises_and_never_reads_plaintext(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        directory.chmod(0o700)
        credential_file = directory / "uis.json"
        credential_file.write_text(PAYLOAD, encoding="utf-8")
        credential_file.chmod(0o700)
        config = config_for(directory, credential_file=credential_file)

        with (
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value=None),
        ):
            status = credentials.credential_backend_status(config)
            self.assertIsNone(status["selected"])
            self.assertFalse(status["available"])
            self.assertIn("不会回退", status["detail"])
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

        self.assertEqual(credential_file.read_text(encoding="utf-8"), PAYLOAD)

    def test_none_disables_all_operations(self):
        config = config_for(Path("/unused"), credential_store="none")

        with (
            patch.object(credentials, "_python_keyring") as keyring,
            patch.object(credentials, "_secret_tool_path") as secret_tool,
        ):
            status = credentials.credential_backend_status(config)
            self.assertEqual(status["selected"], "none")
            self.assertFalse(status["available"])
            with self.assertRaisesRegex(ConfigError, "禁用"):
                credentials.load_credentials("fudan", config)
            with self.assertRaisesRegex(ConfigError, "禁用"):
                credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, config)
            with self.assertRaisesRegex(ConfigError, "禁用"):
                credentials.delete_credentials("fudan", config)

        keyring.assert_not_called()
        secret_tool.assert_not_called()


class FileCredentialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.directory.chmod(0o700)
        self.config = config_for(self.directory, credential_store="file")
        self.path = self.config["config_dir"] / "uis.json"

    def write_valid_file(self, path: Path, text: str = PAYLOAD) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)

    def test_file_round_trip_permissions_and_idempotent_delete(self):
        credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, self.config)

        self.assertTrue(self.path.is_file())
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o700)
        self.assertEqual(self.path.stat().st_nlink, 1)
        self.assertEqual(
            credentials.load_credentials("fudan", self.config),
            {"account": ACCOUNT, "password": TEST_VALUE},
        )
        self.assertEqual(
            credentials.read_credentials_file(self.path),
            {"account": ACCOUNT, "password": TEST_VALUE},
        )

        credentials.delete_credentials("fudan", self.config)
        self.assertFalse(self.path.exists())
        credentials.delete_credentials("fudan", self.config)

    def test_file_backend_never_probes_secure_backends(self):
        with (
            patch.object(credentials, "_python_keyring") as keyring,
            patch.object(credentials, "_secret_tool_path") as secret_tool,
        ):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, self.config)
            credentials.load_credentials("fudan", self.config)
            credentials.delete_credentials("fudan", self.config)

        keyring.assert_not_called()
        secret_tool.assert_not_called()

    def test_explicit_file_and_campus_override(self):
        top_level = self.directory / "top.json"
        campus_path = self.directory / "campus.json"
        self.config["credential_file"] = top_level
        self.config["campus"] = {"credential_file": campus_path}

        credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, self.config)

        self.assertTrue(campus_path.is_file())
        self.assertFalse(top_level.exists())
        status = credentials.credential_backend_status(self.config)
        self.assertEqual(status["credential_file"], str(campus_path))
        self.assertEqual(status["credential_file_source"], "campus.credential_file")

    def test_legacy_campus_credentials_file_alias(self):
        legacy_path = self.directory / "legacy.json"
        self.config["campus"] = {"credentials_file": legacy_path}
        self.write_valid_file(legacy_path)

        self.assertEqual(
            credentials.load_credentials("fudan", self.config),
            {"account": ACCOUNT, "password": TEST_VALUE},
        )
        status = credentials.credential_backend_status(self.config)
        self.assertEqual(status["credential_file"], str(legacy_path))
        self.assertEqual(status["credential_file_source"], "campus.credentials_file")

    def test_read_legacy_file_ignores_extra_fields(self):
        self.write_valid_file(
            self.path,
            json.dumps({"account": ACCOUNT, "password": TEST_VALUE, "extra": "x"}),
        )

        self.assertEqual(
            credentials.read_credentials_file(self.path),
            {"account": ACCOUNT, "password": TEST_VALUE},
        )

    def test_rejects_insecure_parent_mode(self):
        self.write_valid_file(self.path)
        self.path.parent.chmod(0o755)

        with self.assertRaisesRegex(ConfigError, "0700"):
            credentials.read_credentials_file(self.path)
        with self.assertRaisesRegex(ConfigError, "0700"):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, self.config)

    def test_rejects_insecure_file_mode_without_overwriting(self):
        self.write_valid_file(self.path)
        self.path.chmod(0o600)

        with self.assertRaisesRegex(ConfigError, "0700"):
            credentials.read_credentials_file(self.path)
        with self.assertRaisesRegex(ConfigError, "0700"):
            credentials.store_credentials("fudan", ACCOUNT, TEST_VALUE, self.config)
        self.assertEqual(self.path.read_text(encoding="utf-8"), PAYLOAD)

    def test_rejects_symlink(self):
        target = self.directory / "target.json"
        self.write_valid_file(target)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.symlink_to(target)

        with self.assertRaises(ConfigError):
            credentials.read_credentials_file(self.path)
        with self.assertRaises(ConfigError):
            credentials.delete_credentials("fudan", self.config)
        self.assertTrue(target.exists())

    def test_rejects_hardlink(self):
        target = self.directory / "target.json"
        self.write_valid_file(target)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.link(target, self.path)

        with self.assertRaisesRegex(ConfigError, "单链接"):
            credentials.read_credentials_file(self.path)

    def test_rejects_symlink_parent(self):
        real_parent = self.directory / "real"
        real_parent.mkdir(mode=0o700)
        linked_parent = self.directory / "linked"
        linked_parent.symlink_to(real_parent, target_is_directory=True)
        path = linked_parent / "uis.json"
        self.write_valid_file(path)

        with self.assertRaises(ConfigError):
            credentials.read_credentials_file(path)

    def test_read_uses_o_nofollow(self):
        self.write_valid_file(self.path)
        real_open = os.open

        with patch.object(credentials.os, "open", wraps=real_open) as opened:
            credentials.read_credentials_file(self.path)

        file_calls = [
            call for call in opened.call_args_list if call.args[0] == self.path.name
        ]
        self.assertEqual(len(file_calls), 1)
        self.assertTrue(file_calls[0].args[1] & os.O_NOFOLLOW)

    def test_missing_malformed_and_oversized_files_are_config_errors(self):
        with self.assertRaises(ConfigError):
            credentials.read_credentials_file(self.path)

        invalid_values = (
            "{not json",
            "[]",
            json.dumps({"account": ACCOUNT, "password": ""}),
            " " * (credentials._MAX_CREDENTIAL_BYTES + 1),
        )
        for value in invalid_values:
            with self.subTest(value=value[:20]):
                self.write_valid_file(self.path, value)
                with self.assertRaises(ConfigError):
                    credentials.read_credentials_file(self.path)


class ConfigurationTests(unittest.TestCase):
    def test_defaults_use_xdg_config_dir_and_auto(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        config = {"campus": {}}

        with (
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}),
            patch.object(credentials, "_python_keyring", return_value=None),
            patch.object(credentials.shutil, "which", return_value=None),
        ):
            status = credentials.credential_backend_status(config)

        self.assertEqual(status["backend"], "auto")
        self.assertEqual(status["source"], "default")
        self.assertEqual(
            status["credential_file"], str(directory / "scholar-fetch" / "uis.json")
        )
        self.assertEqual(status["credential_file_source"], "default")

    def test_campus_store_overrides_top_level(self):
        config = config_for(
            Path("/unused"),
            credential_store="file",
            campus={"credential_store": "none"},
        )

        with patch.object(credentials, "_python_keyring") as keyring:
            status = credentials.credential_backend_status(config)

        self.assertEqual(status["backend"], "none")
        self.assertEqual(status["source"], "campus")
        keyring.assert_not_called()

    def test_invalid_store_and_provider_are_rejected(self):
        config = config_for(Path("/unused"), credential_store="plaintext")
        with self.assertRaises(ConfigError):
            credentials.credential_backend_status(config)

        config = config_for(Path("/unused"), credential_store="none")
        with self.assertRaises(ConfigError):
            credentials.load_credentials("../escape", config)

    def test_status_does_not_read_credentials(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        config = config_for(directory, credential_store="file")

        with patch.object(credentials, "read_credentials_file") as read:
            status = credentials.credential_backend_status(config)

        self.assertEqual(status["selected"], "file")
        self.assertTrue(status["available"])
        read.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
