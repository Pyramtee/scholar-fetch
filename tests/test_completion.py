"""Offline tests for static bash, zsh, and fish completion generation."""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import cli, completion
from scholar_fetch.errors import ConfigError


class CompletionTests(unittest.TestCase):
    def test_bash_completion_contains_current_command_tree(self):
        script = completion.generate("bash")

        self.assertIn("complete -F _scholar_fetch scholar-fetch", script)
        self.assertIn("status", script)
        self.assertIn("doctor", script)
        self.assertIn("download", script)
        self.assertIn("--service", script)
        self.assertIn("--revision", script)
        self.assertIn("runtime", script)
        self.assertNotIn("cli.parser", script)

    def test_zsh_completion_contains_current_command_tree(self):
        script = completion.generate("zsh")

        self.assertTrue(script.startswith("#compdef scholar-fetch"))
        self.assertIn("compadd", script)
        self.assertIn("status", script)
        self.assertIn("doctor", script)
        self.assertIn("download", script)
        self.assertIn("--service", script)
        self.assertIn("--generation", script)

    def test_fish_completion_contains_current_command_tree(self):
        script = completion.generate("fish")

        self.assertIn("complete -c scholar-fetch", script)
        self.assertIn("-a status", script)
        self.assertIn("-a doctor", script)
        self.assertIn("-a download", script)
        self.assertIn("-l service", script)
        self.assertIn("-l revision", script)
        self.assertIn("__scholar_fetch_is_path auth", script)
        self.assertIn("-a login", script)

    def test_invalid_shell_raises_config_error(self):
        for shell in ("powershell", "", "BASH", None, []):
            with self.subTest(shell=shell):
                with self.assertRaises(ConfigError):
                    completion.generate(shell)

    def test_generation_uses_the_live_parser_tree(self):
        parser = argparse.ArgumentParser(prog="scholar-fetch")
        commands = parser.add_subparsers(dest="cmd", required=True)
        quickstart = commands.add_parser("quickstart", help="custom quickstart")
        quickstart.add_argument("--example", choices=["alpha", "beta"])
        nested = quickstart.add_subparsers(dest="action", required=True)
        nested.add_parser("inspect", help="custom inspect")

        with patch.object(cli, "parser", return_value=parser):
            fish = completion.generate("fish")
            bash = completion.generate("bash")
            zsh = completion.generate("zsh")

        for script in (fish, bash, zsh):
            with self.subTest(script=script[:20]):
                self.assertIn("quickstart", script)
                self.assertIn("inspect", script)
                self.assertIn("--example", script)
                self.assertIn("alpha", script)
                self.assertIn("beta", script)
        self.assertIn("custom quickstart", fish)
        self.assertIn("custom inspect", fish)

    def test_generated_bash_has_expected_structure(self):
        script = completion.generate("bash")
        self.assertEqual(script.count("_scholar_fetch() {"), 1)
        self.assertTrue(script.endswith("\n"))
        self.assertNotIn("\x00", script)


if __name__ == "__main__":
    unittest.main(verbosity=2)
