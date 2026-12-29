"""Offline tests for portal detection and the sandbox HTTPS probe."""

from __future__ import annotations

import io
import json
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.campus.detect import detect_portal  # noqa: E402
from scholar_fetch.errors import ConfigError  # noqa: E402
from scholar_fetch.sandbox import portal_probe  # noqa: E402


class PortalDetectionTests(unittest.TestCase):
    def test_parses_chain_and_recommends_known_provider(self):
        channel = Mock()
        channel.detect_portal.return_value = {
            "redirect_chain": [
                "https://login.example.edu/",
                {"status": 302, "location": "/auth"},
                {"url": "https://xsrz.fudan.edu.cn/login?next=%2F"},
            ],
            "final_url": "https://xsrz.fudan.edu.cn/portal?trace=private",
            "hosts": ["login.example.edu", "xsrz.fudan.edu.cn"],
            "status": 200,
            "page": "PRIVATE PAGE BODY",
            "headers": {"Set-Cookie": "PRIVATE COOKIE"},
        }
        config = {"campus_provider": "manual"}

        result = detect_portal(channel, config)

        channel.detect_portal.assert_called_once_with()
        self.assertEqual(result["recommended_provider"], "fudan")
        self.assertEqual(result["provider"], "fudan")
        self.assertEqual(
            result["recommended_portal_url"], "https://xsrz.fudan.edu.cn/portal"
        )
        self.assertEqual(result["final_host"], "xsrz.fudan.edu.cn")
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["hosts"], ["login.example.edu", "xsrz.fudan.edu.cn"])
        rendered = json.dumps(result)
        self.assertNotIn("PRIVATE", rendered)
        self.assertNotIn("trace=", rendered)

    def test_unknown_host_recommends_manual_and_accepts_final_host(self):
        channel = Mock()
        channel.detect_portal.return_value = {
            "redirects": ["https://login.example.edu/start"],
            "final_host": "portal.example.edu",
        }

        result = detect_portal(channel, {})

        self.assertEqual(result["recommended_provider"], "manual")
        self.assertEqual(
            result["recommended_portal_url"], "https://portal.example.edu/"
        )
        self.assertEqual(
            result["redirect_chain"],
            [
                "https://login.example.edu/start",
                "https://portal.example.edu/",
            ],
        )

    def test_rejects_dangerous_detection_urls(self):
        dangerous = (
            "http://xsrz.fudan.edu.cn/",
            "https://user:password@xsrz.fudan.edu.cn/",
            "https://xsrz.fudan.edu.cn/?X-Amz-Signature=secret",
            "https://xsrz.fudan.edu.cn/?%73ig=secret",
        )
        for url in dangerous:
            with self.subTest(url=url):
                channel = Mock()
                channel.detect_portal.return_value = {"final_url": url}
                with self.assertRaises(ConfigError):
                    detect_portal(channel, {})

    def test_missing_detector_and_channel_failure_are_safe(self):
        with self.assertRaisesRegex(ConfigError, "不支持"):
            detect_portal(object(), {})

        channel = Mock()
        channel.detect_portal.side_effect = RuntimeError("PRIVATE PAGE BODY")
        with self.assertRaises(ConfigError) as raised:
            detect_portal(channel, {})
        self.assertNotIn("PRIVATE", str(raised.exception))

    def test_certificate_interception_returns_actionable_login_required(self):
        channel = Mock()
        channel.detect_portal.return_value = {
            "final_url": "https://huggingface.co/",
            "hosts": ["huggingface.co"],
            "status": None,
            "auth_required": True,
            "reason": "tls_verification",
        }

        result = detect_portal(channel, {})

        self.assertTrue(result["auth_required"])
        self.assertEqual(result["recommended_provider"], "manual")
        self.assertIsNone(result["status"])
        self.assertEqual(result["next_command"], "scholar-fetch auth login --json")
        self.assertIn("认证", result["message"])


class PortalProbeTests(unittest.TestCase):
    def probe(self, target):
        return portal_probe.probe(target, context=Mock())

    def test_follows_three_redirects_and_returns_only_safe_fields(self):
        effects = [(302, "/two"), (301, "/three"), (307, "/final"), (200, None)]
        with patch.object(portal_probe, "_get_once", side_effect=effects) as get:
            result = self.probe("https://one.example/start?trace=private")

        self.assertEqual(
            result,
            {
                "final_url": "https://one.example/final",
                "hosts": ["one.example"],
                "status": 200,
            },
        )
        self.assertEqual(get.call_count, 4)
        self.assertNotIn("trace=", json.dumps(result))

        with patch.object(
            portal_probe, "_get_once", return_value=(302, "https://portal.example/auth")
        ) as get:
            result = self.probe("https://one.example/start")
        self.assertEqual(result["final_url"], "https://portal.example/auth")
        self.assertTrue(result["redirect_not_followed"])
        self.assertEqual(get.call_count, 1)

    def test_cross_host_redirect_is_returned_without_a_second_request(self):
        with patch.object(
            portal_probe,
            "_get_once",
            return_value=(302, "https://portal.example/next?trace=private"),
        ) as get:
            result = self.probe("https://one.example/start")

        self.assertEqual(
            result,
            {
                "final_url": "https://portal.example/next",
                "hosts": ["one.example", "portal.example"],
                "status": 302,
                "redirect_not_followed": True,
            },
        )
        self.assertEqual(get.call_count, 1)
        self.assertNotIn("trace=", json.dumps(result))

    def test_port_change_is_a_cross_host_redirect(self):
        with patch.object(
            portal_probe,
            "_get_once",
            return_value=(302, "https://one.example:8443/next"),
        ) as get:
            result = self.probe("https://one.example/start")

        self.assertEqual(result["final_url"], "https://one.example:8443/next")
        self.assertTrue(result["redirect_not_followed"])
        self.assertEqual(get.call_count, 1)

    def test_rejects_dangerous_redirect_before_following(self):
        dangerous = (
            "http://evil.example/",
            "https://user:password@evil.example/",
            "https://evil.example/?sig=secret",
            "https://evil.example/?X-Amz-Credential=secret",
            "https://evil.example/?%54oKeN=secret",
            "https://evil.example/?sig%5B%5D=secret",
        )
        for location in dangerous:
            with self.subTest(location=location):
                with patch.object(
                    portal_probe, "_get_once", return_value=(302, location)
                ) as get:
                    with self.assertRaises(portal_probe.PortalProbeError):
                        self.probe("https://safe.example/")
                self.assertEqual(get.call_count, 1)

    def test_rejects_dangerous_initial_target_without_request(self):
        dangerous = (
            "http://example.edu/",
            "https://user@example.edu/",
            "https://example.edu/?access_token=secret",
            "https://example.edu/?X-Amz-Security-Token=secret",
            "https://example.edu/?%61pi-key=secret",
            "https://example.edu/?x-amz-algorithm=AWS4-HMAC-SHA256",
            "https://example.edu/?" + "&".join(f"k{i}=v" for i in range(129)),
        )
        with patch.object(portal_probe, "_get_once") as get:
            for target in dangerous:
                with self.subTest(target=target):
                    with self.assertRaises(portal_probe.PortalProbeError):
                        self.probe(target)
        get.assert_not_called()

    def test_redirect_limit_stops_before_a_fifth_request(self):
        effects = [(302, "/two"), (302, "/three"), (302, "/four"), (302, "/five")]
        with patch.object(portal_probe, "_get_once", side_effect=effects) as get:
            with self.assertRaisesRegex(portal_probe.PortalProbeError, "3 个重定向"):
                self.probe("https://one.example/")
        self.assertEqual(get.call_count, 4)

    def test_redirect_limit_also_applies_to_a_cross_host_redirect(self):
        effects = [
            (302, "/two"),
            (302, "/three"),
            (302, "/four"),
            (302, "https://portal.example/five"),
        ]
        with patch.object(portal_probe, "_get_once", side_effect=effects) as get:
            with self.assertRaisesRegex(portal_probe.PortalProbeError, "3 个重定向"):
                self.probe("https://one.example/")
        self.assertEqual(get.call_count, 4)

    def test_ssl_context_requires_certificate_and_hostname_verification(self):
        context = portal_probe._ssl_context({}, None, None)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

        unverified = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        unverified.check_hostname = False
        unverified.verify_mode = ssl.CERT_NONE
        with patch.object(portal_probe, "_get_once") as get:
            with self.assertRaisesRegex(portal_probe.PortalProbeError, "必须验证证书"):
                portal_probe.probe("https://example.edu/", context=unverified)
        get.assert_not_called()

    def test_tls_certificate_error_is_classified_and_connection_closed(self):
        connection = Mock()
        connection.request.side_effect = ssl.SSLCertVerificationError(
            1, "certificate verify failed"
        )
        context = ssl.create_default_context()
        with patch.object(
            portal_probe.http.client, "HTTPSConnection", return_value=connection
        ):
            with self.assertRaises(portal_probe.PortalCertificateError):
                portal_probe._get_once("https://example.edu/", 1.0, context)
        connection.close.assert_called_once()

    def test_certificate_failure_never_disables_verification(self):
        error = portal_probe.PortalCertificateError("certificate required")
        with patch.object(portal_probe, "_get_once", side_effect=error) as get:
            result = self.probe("https://huggingface.co/?trace=private")

        self.assertEqual(
            result,
            {
                "final_url": "https://huggingface.co/",
                "hosts": ["huggingface.co"],
                "status": None,
                "auth_required": True,
                "reason": "tls_verification",
            },
        )
        self.assertEqual(get.call_count, 1)
        self.assertNotIn("trace=", json.dumps(result))

    def test_extracts_single_selected_target(self):
        selected = {
            "targets": {"xsrz.fudan.edu.cn": "192.0.2.10"},
            "trust": "not-used-with-mock-context",
        }
        with patch.object(portal_probe, "_get_once", return_value=(204, None)) as get:
            result = self.probe(selected)
        self.assertEqual(result["final_url"], "https://xsrz.fudan.edu.cn/")
        self.assertEqual(get.call_args.args[0], "https://xsrz.fudan.edu.cn/")

    def test_https_get_has_no_cookie_and_never_reads_body(self):
        response = Mock(status=200)
        response.getheader.return_value = None
        connection = Mock()
        connection.getresponse.return_value = response
        context = ssl.create_default_context()

        with patch.object(
            portal_probe.http.client, "HTTPSConnection", return_value=connection
        ):
            result = portal_probe.probe(
                "https://example.edu/path?safe=1", context=context
            )

        self.assertEqual(result["status"], 200)
        method, target = connection.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(target, "/path?safe=1")
        headers = {
            key.lower(): value
            for key, value in connection.request.call_args.kwargs["headers"].items()
        }
        self.assertNotIn("cookie", headers)
        self.assertNotIn("authorization", headers)
        response.read.assert_not_called()
        connection.close.assert_called_once()

    def test_main_prints_json_only(self):
        stdout = io.StringIO()
        with (
            patch.object(portal_probe, "_get_once", return_value=(200, None)),
            patch.object(portal_probe, "_ssl_context", return_value=Mock()),
            patch.object(sys, "stdout", stdout),
        ):
            status = portal_probe.main(["https://example.edu/"])
        self.assertEqual(status, 0)
        self.assertEqual(
            json.loads(stdout.getvalue()),
            {
                "final_url": "https://example.edu/",
                "hosts": ["example.edu"],
                "status": 200,
            },
        )

    def test_sandbox_dispatch_reads_mounted_target_and_uses_portal_prefix(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        target = Path(temporary.name) / "portal.json"
        target.write_text(
            json.dumps({"host": "example.edu", "address": "192.0.2.10"}),
            encoding="utf-8",
        )
        stdout = io.StringIO()
        with (
            patch.object(portal_probe, "_DEFAULT_INPUT_PATH", target),
            patch.object(portal_probe.sys, "stdin", Mock(buffer=io.BytesIO(b""))),
            patch.object(portal_probe, "_get_once", return_value=(200, None)),
            patch.object(portal_probe, "_ssl_context", return_value=Mock()),
            patch.object(sys, "stdout", stdout),
        ):
            status = portal_probe.main([])
        self.assertEqual(status, 0)
        self.assertTrue(stdout.getvalue().startswith("PORTAL {"))
        self.assertEqual(
            json.loads(stdout.getvalue().removeprefix("PORTAL "))["status"], 200
        )


if __name__ == "__main__":
    unittest.main()
