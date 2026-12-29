"""Offline checks for the pinned Ubuntu arm64 ScholarTool profile."""

from __future__ import annotations

import json
import platform
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
PROFILES = ROOT / "src" / "scholar_fetch" / "profiles"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class Arm64ProfileTests(unittest.TestCase):
    def setUp(self):
        self.profile = json.loads(
            (PROFILES / "v2-arm64.json").read_text(encoding="utf-8")
        )
        self.browser_libs = json.loads(
            (PROFILES / "browser-libs-arm64.json").read_text(encoding="utf-8")
        )

    def assert_pinned_artifact(self, item):
        self.assertIsInstance(item, dict)
        self.assertIsInstance(item.get("url"), str)
        self.assertTrue(item["url"].startswith("https://"))
        self.assertRegex(item.get("sha256", ""), SHA256_RE)

    def test_profile_files_are_json_objects(self):
        self.assertIsInstance(self.profile, dict)
        self.assertIsInstance(self.browser_libs, dict)

    def test_profile_keeps_v2_schema_and_adds_architecture(self):
        v2 = json.loads((PROFILES / "v2.json").read_text(encoding="utf-8"))

        self.assertEqual(set(self.profile), set(v2) | {"architecture"})
        self.assertEqual(self.profile["schema_version"], v2["schema_version"])
        self.assertEqual(self.profile["version"], v2["version"])
        self.assertEqual(set(self.profile["packages"]), set(v2["packages"]))

    def test_architecture_marker_is_arm64(self):
        self.assertEqual(self.profile["architecture"], "arm64")

    @unittest.skipUnless(
        platform.machine().lower() in {"aarch64", "arm64"},
        "requires an arm64 runner",
    )
    def test_arm64_runner_selects_arm64_defaults(self):
        from scholar_fetch import config, packages

        self.assertEqual(config._default_profile_name(), "v2-arm64")
        self.assertEqual(packages.browser_libs(), self.browser_libs)

    def test_scholartool_uses_official_arm64_artifact(self):
        scholartool = self.profile["packages"]["scholartool"]

        self.assertEqual(
            scholartool["url"],
            "https://download.scholar.edu.cn/scholartool/scholartool-linux-arm64",
        )
        self.assertEqual(
            scholartool["sha256"],
            "8f2379228c0b9649f6c58617ecfcc431e85363b8a864e1a2bde82f2b5692836e",
        )
        self.assertNotIn("amd64", scholartool["url"])

    def test_all_profile_packages_are_pinned_arm64_artifacts(self):
        for name, item in self.profile["packages"].items():
            with self.subTest(package=name):
                self.assert_pinned_artifact(item)
                if name != "scholartool":
                    self.assertTrue(item["url"].endswith("_arm64.deb"))

    def test_browser_libraries_match_v2_names_and_are_pinned_arm64_debs(self):
        amd64_libs = json.loads(
            (PROFILES / "browser-libs.json").read_text(encoding="utf-8")
        )

        self.assertEqual(set(self.browser_libs), set(amd64_libs))
        for name, item in self.browser_libs.items():
            with self.subTest(package=name):
                self.assert_pinned_artifact(item)
                self.assertTrue(item["url"].endswith("_arm64.deb"))
                self.assertIn("launchpad.net/ubuntu/", item["url"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
