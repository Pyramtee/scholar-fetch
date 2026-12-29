"""Offline tests for entry-point campus provider discovery."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.campus import registry  # noqa: E402
from scholar_fetch.campus.base import CampusProvider  # noqa: E402
from scholar_fetch.campus.fudan import FudanProvider  # noqa: E402
from scholar_fetch.campus.manual import ManualProvider  # noqa: E402
from scholar_fetch.errors import ConfigError  # noqa: E402


class ExternalProvider(CampusProvider):
    name = "external"

    def status(self, ctx: Any) -> str:
        return "ready"

    def login(self, ctx: Any) -> dict[str, Any]:
        return {"state": "ready"}

    def inspect(self, ctx: Any) -> dict[str, Any]:
        return {"provider": self.name}


class InstanceProvider(ExternalProvider):
    name = "instance"


class DuplicateExternalProvider(ExternalProvider):
    name = "external"


class ReservedProvider(ExternalProvider):
    name = "manual"


class EmptyNameProvider(ExternalProvider):
    name = ""


class WhitespaceNameProvider(ExternalProvider):
    name = "   "


class MissingMethodProvider(ExternalProvider):
    name = "missing_method"
    inspect = None


class InvalidCredentialCapabilityProvider(ExternalProvider):
    name = "invalid_credential_capability"
    requires_credentials = "yes"


class InvalidRequiredToolsProvider(ExternalProvider):
    name = "invalid_required_tools"
    required_tools = "node"


class InvalidRequiredToolNameProvider(ExternalProvider):
    name = "invalid_required_tool_name"
    required_tools = ("node", "")


class ConstructorFailureProvider(ExternalProvider):
    name = "constructor_failure"

    def __init__(self) -> None:
        raise RuntimeError("constructor failed")


def make_entry_point(
    loaded: Any = None,
    *,
    name: str = "example",
    value: str = "my_package.provider:ExampleProvider",
    error: Exception | None = None,
) -> Mock:
    entry_point = Mock()
    entry_point.name = name
    entry_point.value = value
    if error is None:
        entry_point.load.return_value = loaded
    else:
        entry_point.load.side_effect = error
    return entry_point


class ProviderRegistryTests(unittest.TestCase):
    def setUp(self):
        cache_patch = patch.object(registry, "_EXTERNAL_PROVIDERS", None)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)

    def test_builtin_providers_remain_available(self):
        with patch.object(registry, "entry_points", return_value=[]) as discover:
            manual = registry.get_provider("manual")
            fudan = registry.get_provider("fudan")
            providers = registry.list_providers()

        self.assertIsInstance(manual, ManualProvider)
        self.assertIsInstance(fudan, FudanProvider)
        self.assertFalse(manual.requires_credentials)
        self.assertEqual(manual.required_tools, ())
        self.assertTrue(fudan.requires_credentials)
        self.assertEqual(fudan.required_tools, ("node", "chromium"))
        self.assertEqual(set(providers), {"manual", "fudan"})
        self.assertIsInstance(providers["manual"], ManualProvider)
        self.assertIsInstance(providers["fudan"], FudanProvider)
        discover.assert_called_once_with(group="scholar_fetch.providers")

    def test_external_class_and_instance_are_discovered_and_cached(self):
        class_entry_point = make_entry_point(ExternalProvider)
        instance = InstanceProvider()
        instance_entry_point = make_entry_point(
            instance,
            name="instance",
            value="my_package.provider:instance",
        )

        with patch.object(
            registry,
            "entry_points",
            return_value=[class_entry_point, instance_entry_point],
        ) as discover:
            external = registry.get_provider("external")
            self.assertIsInstance(external, ExternalProvider)
            self.assertFalse(external.requires_credentials)
            self.assertEqual(external.required_tools, ())
            self.assertIs(registry.get_provider("external"), external)
            self.assertIs(registry.get_provider("instance"), instance)
            providers = registry.list_providers()
            self.assertIs(providers["external"], external)
            self.assertIs(providers["instance"], instance)

        self.assertEqual(set(providers), {"manual", "fudan", "external", "instance"})
        discover.assert_called_once_with(group="scholar_fetch.providers")
        class_entry_point.load.assert_called_once_with()
        instance_entry_point.load.assert_called_once_with()

    def test_duplicate_names_do_not_replace_builtin_or_first_external(self):
        reserved_entry_point = make_entry_point(ReservedProvider)
        first_entry_point = make_entry_point(ExternalProvider)
        duplicate_entry_point = make_entry_point(
            DuplicateExternalProvider,
            name="duplicate",
            value="my_package.provider:duplicate",
        )

        with patch.object(
            registry,
            "entry_points",
            return_value=[
                reserved_entry_point,
                first_entry_point,
                duplicate_entry_point,
            ],
        ):
            providers = registry.list_providers()
            self.assertIsInstance(registry.get_provider("manual"), ManualProvider)
            self.assertIsInstance(providers["external"], ExternalProvider)
            self.assertIs(providers["external"], registry.get_provider("external"))

        reserved_entry_point.load.assert_called_once_with()
        duplicate_entry_point.load.assert_called_once_with()

    def test_invalid_providers_raise_clear_config_errors(self):
        cases = [
            (object, "CampusProvider 子类或实例"),
            (object(), "CampusProvider 子类或实例"),
            (EmptyNameProvider, "provider.name"),
            (WhitespaceNameProvider, "provider.name"),
            (MissingMethodProvider(), "status/login/inspect"),
            (
                InvalidCredentialCapabilityProvider,
                "requires_credentials 必须是布尔值",
            ),
            (InvalidRequiredToolsProvider, "required_tools"),
            (InvalidRequiredToolNameProvider, "required_tools"),
            (ConstructorFailureProvider, "实例化失败"),
        ]

        for loaded, expected in cases:
            with self.subTest(loaded=loaded):
                entry_point = make_entry_point(loaded)
                with patch.object(registry, "entry_points", return_value=[entry_point]):
                    with self.assertRaises(ConfigError) as caught:
                        registry.list_providers()

                message = str(caught.exception)
                self.assertIn(entry_point.name, message)
                self.assertIn(entry_point.value, message)
                self.assertIn(expected, message)

    def test_entry_point_load_failure_raises_config_error(self):
        entry_point = make_entry_point(error=ImportError("dependency missing"))

        with patch.object(registry, "entry_points", return_value=[entry_point]):
            with self.assertRaises(ConfigError) as caught:
                registry.list_providers()

        message = str(caught.exception)
        self.assertIn(entry_point.name, message)
        self.assertIn(entry_point.value, message)
        self.assertIn("ImportError", message)
        self.assertIn("dependency missing", message)

    def test_discovery_failure_raises_config_error(self):
        with patch.object(
            registry,
            "entry_points",
            side_effect=RuntimeError("metadata index unavailable"),
        ):
            with self.assertRaises(ConfigError) as caught:
                registry.list_providers()

        message = str(caught.exception)
        self.assertIn("scholar_fetch.providers", message)
        self.assertIn("RuntimeError", message)
        self.assertIn("metadata index unavailable", message)

    def test_unknown_provider_raises_config_error(self):
        with patch.object(registry, "entry_points", return_value=[]):
            with self.assertRaisesRegex(ConfigError, "未知校园 provider: unknown"):
                registry.get_provider("unknown")


if __name__ == "__main__":
    unittest.main()
