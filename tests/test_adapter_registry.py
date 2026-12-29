"""Offline contracts for built-in and entry-point download adapters."""

from __future__ import annotations

import argparse
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.adapters import (  # noqa: E402
    GCS_SPEC,
    HF_SPEC,
    AdapterSpec,
    get_adapter,
    list_adapters,
)
from scholar_fetch.adapters import registry  # noqa: E402
from scholar_fetch import cli  # noqa: E402
from scholar_fetch.errors import ConfigError  # noqa: E402


class ExternalSpec(AdapterSpec):
    def __init__(
        self,
        name: str = "demo",
        module: str = "scholar_fetch.gcs_adapter",
    ) -> None:
        super().__init__(
            name=name,
            module=module,
            default_host="example.org",
            runtime="python",
        )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--value")

    def build_job(self, args: argparse.Namespace) -> dict[str, object]:
        return {"source": self.name, "value": getattr(args, "value", None)}

    def default_destination(self, job: dict[str, object]) -> Path:
        return Path("demo-output")

    def validate_job(self, job: dict[str, object]) -> None:
        if job.get("source") != self.name:
            raise ValueError("source mismatch")

    def describe(self, job: dict[str, object], result: dict[str, object]) -> str:
        return self.name


class EntryPoint:
    def __init__(self, name: str, value: object) -> None:
        self.name = name
        self.value = value

    def load(self) -> object:
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class AdapterRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        registry.clear_cache()
        self.addCleanup(registry.clear_cache)
        patcher = patch.object(registry, "entry_points", return_value=[])
        self.entry_points = patcher.start()
        self.addCleanup(patcher.stop)

    def test_builtin_specs_and_source_specific_parsers(self) -> None:
        specs = list_adapters()
        self.assertEqual(set(specs), {"hf", "gcs"})
        self.assertEqual(HF_SPEC.runtime, "hf")
        self.assertEqual(HF_SPEC.default_host, "huggingface.co")
        self.assertEqual(HF_SPEC.module, "scholar_fetch.hf_adapter")
        self.assertEqual(GCS_SPEC.runtime, "python")
        self.assertEqual(GCS_SPEC.default_host, "www.googleapis.com")
        self.assertEqual(GCS_SPEC.endpoint_key, "gcs_endpoint")
        self.assertEqual(
            GCS_SPEC.allowed_endpoints,
            ("www.googleapis.com", "storage.googleapis.com"),
        )

        hf_parser = argparse.ArgumentParser()
        HF_SPEC.configure_parser(hf_parser)
        hf_options = {
            option for action in hf_parser._actions for option in action.option_strings
        }
        self.assertNotIn("--include", hf_options)
        self.assertNotIn("--max-workers", hf_options)
        self.assertNotIn("--allow-login", hf_options)
        hf_args = hf_parser.parse_args(
            [
                "org/repo",
                "weights/",
                "--type",
                "dataset",
                "--revision",
                "main",
                "--local-dir",
                "output",
                "--dry-run",
            ]
        )
        hf_args.workers = 2
        hf_job = HF_SPEC.build_job(hf_args)
        self.assertEqual(
            hf_job,
            {
                "source": "hf",
                "repo": "org/repo",
                "repo_type": "dataset",
                "files": ["weights/"],
                "revision": "main",
                "include": None,
                "exclude": None,
                "workers": 2,
                "connections": 0,
                "min_split_size": 8 * 1024 * 1024,
                "range_retries": 3,
                "dry_run": True,
                "sha256": None,
                "max_files": None,
                "max_bytes": None,
            },
        )
        HF_SPEC.validate_job(hf_job)
        self.assertEqual(HF_SPEC.default_destination(hf_job), Path("repo"))
        self.assertEqual(
            HF_SPEC.describe(hf_job, {"commit": "a" * 40}),
            "org/repo " + "a" * 40,
        )

        gcs_parser = argparse.ArgumentParser()
        GCS_SPEC.configure_parser(gcs_parser)
        gcs_options = {
            option for action in gcs_parser._actions for option in action.option_strings
        }
        self.assertNotIn("--exclude", gcs_options)
        self.assertNotIn("--timeout", gcs_options)
        gcs_args = gcs_parser.parse_args(
            [
                "gs://sample/input/",
                "--recursive",
                "--local-dir",
                "output",
                "--dry-run",
            ]
        )
        gcs_job = GCS_SPEC.build_job(gcs_args)
        self.assertEqual(
            gcs_job,
            {
                "source": "gcs",
                "bucket": "sample",
                "object": "input/",
                "recursive": True,
                "generation": None,
                "include": None,
                "exclude": None,
                "workers": 4,
                "connections": 0,
                "min_split_size": 8 * 1024 * 1024,
                "range_retries": 3,
                "dry_run": True,
                "sha256": None,
                "max_files": None,
                "max_bytes": None,
            },
        )
        GCS_SPEC.validate_job(gcs_job)
        self.assertEqual(GCS_SPEC.default_destination(gcs_job), Path("sample"))
        self.assertEqual(GCS_SPEC.describe(gcs_job, {}), "gs://sample/input/")

    def test_cli_discovers_external_adapter_commands(self) -> None:
        spec = ExternalSpec()
        with patch.object(cli, "list_adapters", return_value={"demo": spec}):
            args = cli.parser().parse_args(["demo", "download", "--value", "x"])
        self.assertEqual(args.cmd, "demo")
        self.assertEqual(args.value, "x")
        self.assertFalse(args.atomic)

    def test_external_entry_point_class_and_instance(self) -> None:
        for value in (ExternalSpec, ExternalSpec()):
            with self.subTest(value=type(value).__name__):
                registry.clear_cache()
                self.entry_points.return_value = [EntryPoint("demo", value)]
                spec = get_adapter("demo")
                self.assertIsInstance(spec, ExternalSpec)
                self.assertEqual(spec.name, "demo")
                self.assertEqual(spec.default_host, "example.org")

    def test_external_cannot_override_builtin(self) -> None:
        self.entry_points.return_value = [EntryPoint("hf", HF_SPEC)]
        self.assertIs(get_adapter("hf"), HF_SPEC)

    def test_duplicate_external_names_keep_the_first_spec(self) -> None:
        first = ExternalSpec()
        self.entry_points.return_value = [
            EntryPoint("first", first),
            EntryPoint("second", ExternalSpec()),
        ]
        self.assertIs(get_adapter("demo"), first)

    def test_invalid_specs_are_config_errors(self) -> None:
        bad_runtime = ExternalSpec()
        bad_runtime.runtime = "other"  # type: ignore[assignment]
        missing_methods = types.SimpleNamespace(
            name="demo",
            module="demo",
            default_host="example.org",
            runtime="python",
        )
        cases = [
            EntryPoint("demo", object()),
            EntryPoint("demo", bad_runtime),
            EntryPoint("demo", missing_methods),
            EntryPoint("demo", ExternalSpec(module="not-a-module")),
            EntryPoint("demo", ImportError("broken plugin")),
        ]
        for entry_point in cases:
            with self.subTest(entry_point=entry_point.name):
                registry.clear_cache()
                self.entry_points.return_value = [entry_point]
                with self.assertRaises(ConfigError):
                    list_adapters()

    def test_invalid_adapter_names_are_config_errors(self) -> None:
        invalid_names = (
            "",
            "Bad",
            "bad name",
            "bad/name",
            ".hidden",
            "_hidden",
            "1st",
            "café",
            "bad\n",
        )
        for name in invalid_names:
            with self.subTest(name=name):
                registry.clear_cache()
                self.entry_points.return_value = [
                    EntryPoint("demo", ExternalSpec(name=name))
                ]
                with self.assertRaises(ConfigError):
                    list_adapters()

    def test_reserved_adapter_names_are_config_errors(self) -> None:
        for name in sorted(registry.RESERVED_NAMES - registry.BUILTIN_SPECS.keys()):
            with self.subTest(name=name):
                registry.clear_cache()
                self.entry_points.return_value = [
                    EntryPoint("demo", ExternalSpec(name=name))
                ]
                with self.assertRaisesRegex(ConfigError, "内置命令冲突"):
                    list_adapters()

    def test_invalid_info_actions_are_config_errors(self) -> None:
        invalid_actions = (
            ("download",),
            ("plan",),
            ("info", "info"),
            ("Bad",),
            ("bad action",),
            ["info"],
            (1,),
        )
        for actions in invalid_actions:
            with self.subTest(actions=actions):
                spec = ExternalSpec()
                spec.info_actions = actions  # type: ignore[assignment]
                registry.clear_cache()
                self.entry_points.return_value = [EntryPoint("demo", spec)]
                with self.assertRaises(ConfigError):
                    list_adapters()

    def test_discovery_is_cached_until_cleared(self) -> None:
        list_adapters()
        get_adapter("hf")
        self.assertEqual(self.entry_points.call_count, 1)
        registry.clear_cache()
        list_adapters()
        self.assertEqual(self.entry_points.call_count, 2)

    def test_discovery_failure_and_unknown_adapter_are_config_errors(self) -> None:
        self.entry_points.side_effect = RuntimeError("metadata unavailable")
        with self.assertRaisesRegex(ConfigError, "scholar_fetch.adapters"):
            list_adapters()
        self.entry_points.side_effect = None
        registry.clear_cache()
        with self.assertRaisesRegex(ConfigError, "未知下载 adapter"):
            get_adapter("missing")

    def test_module_file_resolves_runtime_module(self) -> None:
        self.assertEqual(
            GCS_SPEC.module_file(),
            (ROOT / "src/scholar_fetch/gcs_adapter.py").resolve(),
        )
        mount, top_level = GCS_SPEC.module_mount()
        self.assertEqual(mount, (ROOT / "src/scholar_fetch").resolve())
        self.assertEqual(top_level, "scholar_fetch")

        with tempfile.TemporaryDirectory() as directory:
            module_path = Path(directory) / "external_adapter_fixture.py"
            module_path.write_text("VALUE = 1\n")
            sys.path.insert(0, directory)
            self.addCleanup(sys.path.remove, directory)
            self.addCleanup(sys.modules.pop, "external_adapter_fixture", None)
            spec = ExternalSpec(module="external_adapter_fixture")
            self.assertEqual(spec.module_file(), module_path.resolve())
            self.assertEqual(
                spec.module_mount(), (module_path.resolve(), "external_adapter_fixture")
            )

    def test_module_file_errors_are_config_errors(self) -> None:
        with self.assertRaises(ConfigError):
            ExternalSpec(module="module_that_does_not_exist_123").module_file()
        with patch(
            "scholar_fetch.adapters.base.importlib.util.find_spec",
            return_value=types.SimpleNamespace(origin=None),
        ):
            with self.assertRaises(ConfigError):
                ExternalSpec().module_file()


if __name__ == "__main__":
    unittest.main()
