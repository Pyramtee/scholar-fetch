"""Offline tests for user configuration and profile loading."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import config as config_module
from scholar_fetch.errors import ConfigError


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_home = self.base / "config"
        self.cache_home = self.base / "cache"
        environment = patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.config_home),
                "XDG_CACHE_HOME": str(self.cache_home),
                "SCHOLAR_FETCH_SITE": "",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def write_json(self, path: Path, value) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_defaults_use_xdg_and_do_not_read_repository_site(self):
        config = config_module.load_config()

        self.assertEqual(config["active_profile"], "v2")
        self.assertIsNone(config["package_host"])
        self.assertEqual(config["campus_provider"], "manual")
        self.assertEqual(config["campus"], {})
        self.assertEqual(config["http_timeout"], 60)
        self.assertEqual(config["cache_dir"], self.cache_home / "scholar-fetch")
        self.assertEqual(config["config_dir"], self.config_home / "scholar-fetch")
        self.assertIsInstance(config["cache_dir"], Path)
        self.assertIsInstance(config["config_dir"], Path)
        self.assertIsNone(config["portal_url"])
        for key in ("portal_ip", "idp_ip", "guide_ip"):
            self.assertIsNone(config[key])
        for key in ("bwrap", "node", "chromium", "hf_prefix"):
            self.assertTrue(config[key] is None or isinstance(config[key], str))

    def test_explicit_path_has_highest_priority(self):
        environment_site = self.write_json(
            self.base / "environment.json", {"package_host": "environment-host"}
        )
        self.write_json(
            self.config_home / "scholar-fetch/site.json",
            {"package_host": "xdg-host"},
        )
        explicit_site = self.write_json(
            self.base / "explicit.json",
            {"package_host": "explicit-host", "http_timeout": 12},
        )

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(environment_site)}):
            config = config_module.load_config(explicit_site)

        self.assertEqual(config["package_host"], "explicit-host")
        self.assertEqual(config["http_timeout"], 12)

    def test_environment_path_overrides_xdg(self):
        environment_site = self.write_json(
            self.base / "environment.json", {"package_host": "environment-host"}
        )
        self.write_json(
            self.config_home / "scholar-fetch/site.json",
            {"package_host": "xdg-host"},
        )

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(environment_site)}):
            config = config_module.load_config()

        self.assertEqual(config["package_host"], "environment-host")

    def test_resolve_config_path_uses_explicit_then_environment_then_xdg(self):
        explicit = self.base / "explicit.json"
        environment = self.base / "environment.json"

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(environment)}):
            self.assertEqual(config_module.resolve_config_path(explicit), explicit)
            self.assertEqual(config_module.resolve_config_path(), environment)

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": "   "}):
            self.assertEqual(
                config_module.resolve_config_path(),
                self.config_home / "scholar-fetch/site.json",
            )

    def test_missing_environment_file_does_not_fall_back_to_xdg(self):
        self.write_json(
            self.config_home / "scholar-fetch/site.json",
            {"package_host": "xdg-host"},
        )
        missing = self.base / "missing-environment.json"

        with patch.dict(os.environ, {"SCHOLAR_FETCH_SITE": str(missing)}):
            with self.assertRaises(ConfigError):
                config_module.load_config()
            config = config_module.load_config(allow_missing=True)

        self.assertIsNone(config["package_host"])
        self.assertEqual(config["config_dir"], self.config_home / "scholar-fetch")

    def test_missing_explicit_file_requires_allow_missing(self):
        missing = self.base / "missing-explicit.json"

        with self.assertRaises(ConfigError):
            config_module.load_config(missing)

        config = config_module.load_config(missing, allow_missing=True)
        self.assertIsNone(config["package_host"])

    def test_allow_missing_must_be_boolean(self):
        for value in (None, 0, 1, "false"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ConfigError, "allow_missing"):
                    config_module.load_config(allow_missing=value)

    def test_xdg_site_is_loaded_when_present(self):
        self.write_json(
            self.config_home / "scholar-fetch/site.json",
            {
                "active_profile": "v2",
                "package_host": "xdg-host",
                "campus_provider": "manual",
                "credential_store": "secret-tool",
                "campus": {
                    "portal_url": "https://portal.example.edu.cn/",
                    "credential_store": "secret-tool",
                },
                "cache_dir": str(self.base / "custom-cache"),
                "config_dir": str(self.base / "custom-config"),
            },
        )

        config = config_module.load_config()

        self.assertEqual(config["package_host"], "xdg-host")
        self.assertEqual(config["cache_dir"], self.base / "custom-cache")
        self.assertEqual(config["config_dir"], self.base / "custom-config")
        self.assertEqual(config["credential_store"], "secret-tool")
        self.assertEqual(config["campus"]["credential_store"], "secret-tool")
        self.assertEqual(
            config["campus"]["portal_url"], "https://portal.example.edu.cn/"
        )

    def test_invalid_json_raises_config_error(self):
        path = self.base / "broken.json"
        path.write_text("{not json", encoding="utf-8")

        with self.assertRaises(ConfigError):
            config_module.load_config(path)

    def test_non_object_json_raises_config_error(self):
        path = self.write_json(self.base / "list.json", [])

        with self.assertRaises(ConfigError):
            config_module.load_config(path)

    def test_validate_config_rejects_invalid_values(self):
        valid = config_module.load_config()
        invalid_values = (
            ("active_profile", "../escape"),
            ("package_host", ""),
            ("http_timeout", 0),
            ("http_timeout", True),
            ("http_timeout", float("nan")),
            ("campus_provider", " "),
            ("campus", []),
            ("cache_dir", 123),
            ("config_dir", ""),
            ("credential_store", "secret_tool"),
            ("node", 123),
        )
        for key, value in invalid_values:
            with self.subTest(key=key, value=value):
                candidate = dict(valid)
                candidate[key] = value
                with self.assertRaises(ConfigError):
                    config_module.validate_config(candidate)

    def test_legacy_ip_fields_are_accepted(self):
        config = config_module.load_config()
        config.update(
            {
                "portal_ip": "192.0.2.10",
                "idp_ip": "192.0.2.11",
                "guide_ip": "192.0.2.12",
            }
        )

        self.assertIsNone(config_module.validate_config(config))

    def test_builtin_profile_loads_and_validates(self):
        profile = config_module.load_profile(
            "v2", {"config_dir": self.base / "unused-config"}
        )

        self.assertEqual(profile["version"], "2.0.0")
        self.assertIn("scholartool", profile["packages"])
        self.assertRegex(
            profile["packages"]["scholartool"]["sha256"], r"^[0-9a-f]{64}$"
        )

    def test_user_profile_overrides_builtin(self):
        user_profile = self.write_json(
            self.base / "config/profiles/v2.json",
            {
                "version": "user-version",
                "packages": {
                    "scholartool": {
                        "url": "https://packages.example/scholartool",
                        "sha256": "a" * 64,
                    }
                },
            },
        )

        profile = config_module.load_profile("v2", {"config_dir": self.base / "config"})

        self.assertEqual(profile["version"], "user-version")
        self.assertTrue(user_profile.is_file())

    def test_explicit_profile_path_loads(self):
        path = self.write_json(
            self.base / "candidate.json",
            {
                "version": "candidate",
                "packages": {
                    "scholartool": {
                        "url": "https://packages.example/scholartool",
                        "sha256": "b" * 64,
                    }
                },
            },
        )

        profile = config_module.load_profile(path, {"config_dir": self.base})

        self.assertEqual(profile["version"], "candidate")

    def test_invalid_profile_sha256_raises_config_error(self):
        path = self.write_json(
            self.base / "bad-profile.json",
            {
                "version": "bad",
                "packages": {
                    "scholartool": {
                        "url": "https://packages.example/scholartool",
                        "sha256": "A" * 64,
                    }
                },
            },
        )

        with self.assertRaises(ConfigError):
            config_module.load_profile(path, {"config_dir": self.base})

    def test_invalid_profile_json_raises_config_error(self):
        path = self.base / "bad-profile.json"
        path.write_text("{", encoding="utf-8")

        with self.assertRaises(ConfigError):
            config_module.load_profile(path, {"config_dir": self.base})

    def test_config_init_creates_and_does_not_overwrite(self):
        destination = self.base / "nested/site.json"

        created = config_module.config_init(destination)

        self.assertEqual(created, destination)
        data = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(data["active_profile"], "v2")
        self.assertIsNone(data["package_host"])
        self.assertEqual(data["campus_provider"], "manual")
        self.assertEqual(data["campus"]["portal_url"], "https://portal.example.edu.cn/")

        destination.write_text('{"sentinel": true}\n', encoding="utf-8")
        with self.assertRaises(ConfigError):
            config_module.config_init(destination)
        self.assertEqual(
            json.loads(destination.read_text(encoding="utf-8")), {"sentinel": True}
        )

        config_module.config_init(destination, force=True)
        self.assertEqual(
            json.loads(destination.read_text(encoding="utf-8"))["active_profile"],
            "v2",
        )

    def test_example_contains_no_machine_specific_values(self):
        text = (ROOT / "site.example.json").read_text(encoding="utf-8")

        for forbidden in ("GA100", "/home/", "miniforge3", "ms-playwright"):
            self.assertNotIn(forbidden, text)
        self.assertIn('"campus_provider": "manual"', text)
        self.assertIn('"portal_url": "https://portal.example.edu.cn/"', text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
