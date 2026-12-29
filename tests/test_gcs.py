"""Exercise the actual GCS selection, CRC32C, resume and sandbox boundaries offline."""

import io
import json
import subprocess as sp
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from scholar_fetch import channel, output
from scholar_fetch import gcs_adapter as gcs

SAMPLE = b"123456789"
META = {
    "name": "input/file.bin",
    "generation": "123",
    "size": "9",
    "crc32c": "4waSgw==",
}
JOB = {
    "source": "gcs",
    "bucket": "sample",
    "object": "input/file.bin",
    "recursive": False,
    "generation": None,
    "include": None,
    "exclude": None,
    "workers": 2,
    "dry_run": False,
    "sha256": None,
}


def fake_storage(
    status=200, body=SAMPLE, content_range=None, received=None, generation=None
):
    api = gcs.Storage("www.googleapis.com", 10, None)
    api.metadata = Mock(return_value=META)

    @contextmanager
    def request(path, query, offset):
        if received is not None:
            received.append((path, query, offset))
        response = io.BytesIO(body)
        response.status = status

        def getheader(key, default=None):
            if key == "Content-Range":
                return content_range
            if key == "X-Goog-Generation" and generation is not None:
                return generation
            return default

        response.getheader = getheader
        yield response

    api.get = request
    return api


class TestGcs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.item = gcs.record(META, "file.bin")
        self.part = gcs.partial_path(self.root / ".cache/gcs", self.item)
        self.part.parent.mkdir(parents=True)

    def test_inputs(self):
        self.assertEqual(
            gcs.parse_uri("https://storage.googleapis.com/sample/a%20b%2Fc%2Bd"),
            ("sample", "a b/c+d"),
        )
        self.assertEqual(gcs.parse_uri("gs://sample/a%20b"), ("sample", "a%20b"))
        for bad in (
            "gs://sample/",
            "gs://sample/a//b",
            "gs://sample/x/../y",
            "https://storage.googleapis.com/sample/%2e%2e/file",
            "gs://sample/name?key=secret",
            "https://storage.googleapis.com@example.org/sample/x",
            "file:///etc/passwd",
        ):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                gcs.parse_uri(bad)
        with self.assertRaises(ValueError):
            gcs.parse_uri("gs://sample/a", True)
        for fields in (
            {"generation": "12.3"},
            {"include": ["*"]},
            {"recursive": True, "generation": "1"},
            {"sha256": "00"},
        ):
            with self.assertRaises(ValueError):
                output.validate_job({**JOB, **fields})

    def test_dry_run(self):
        api = fake_storage()
        api.get = Mock(side_effect=AssertionError("no media on dry run"))
        result = gcs.fetch({**JOB, "dry_run": True}, api, self.root)
        self.assertEqual(result["files"], [self.item])
        self.assertIn("input%2Ffile.bin", api.metadata.call_args.args[0])
        with self.assertRaises(ValueError):
            list(api.plan({**JOB, "generation": "456"}))

    def test_paged_listing_and_filter(self):
        api = fake_storage()
        api.metadata.side_effect = [
            {
                "nextPageToken": "two",
                "items": [META, {**META, "name": "input/foo.txt"}],
            },
            {
                "items": [
                    {**META, "name": "input/sub/data.bin"},
                    {**META, "name": "input/sub/ignore.bin"},
                ]
            },
        ]
        files = list(
            api.plan(
                {
                    **JOB,
                    "recursive": True,
                    "object": "input/",
                    "include": ["*.bin"],
                    "exclude": ["*ignore*"],
                }
            )
        )
        self.assertEqual([f["path"] for f in files], ["file.bin", "sub/data.bin"])
        self.assertEqual(api.metadata.call_args.args[1]["pageToken"], "two")

    def test_recursive_plan_rejects_changed_missing_and_extra_before_transfer(self):
        second_meta = {
            **META,
            "name": "input/sub/two.bin",
            "generation": "124",
            "size": "4",
            "crc32c": "AAAAAA==",
        }
        approved = [
            gcs.record(META, "file.bin"),
            gcs.record(second_meta, "sub/two.bin"),
        ]
        expected = [
            {key: item[key] for key in ("path", "size", "generation", "crc32c")}
            for item in approved
        ]
        cases = {
            "changed-generation": [META, {**second_meta, "generation": "999"}],
            "changed-crc": [META, {**second_meta, "crc32c": "4waSgw=="}],
            "changed-size": [META, {**second_meta, "size": "5"}],
            "missing": [META],
            "extra": [META, second_meta, {**second_meta, "name": "input/extra"}],
        }
        dest = self.root / "output"
        for case, items in cases.items():
            api = fake_storage()
            api.metadata.return_value = {"items": items}
            api.get = Mock(
                side_effect=AssertionError("metadata mismatch transferred data")
            )
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "plan"):
                gcs.fetch(
                    {
                        **JOB,
                        "recursive": True,
                        "object": "input/",
                        "expected_files": expected,
                    },
                    api,
                    dest,
                )
            api.get.assert_not_called()
            self.assertFalse(dest.exists())

    def test_recursive_plan_requires_complete_version_pins(self):
        expected = [
            {
                "path": "file.bin",
                "size": 9,
                "generation": "123",
                "crc32c": "4waSgw==",
            }
        ]
        for missing in ("size", "generation", "crc32c"):
            api = fake_storage()
            api.metadata.return_value = {"items": [META]}
            api.get = Mock(
                side_effect=AssertionError("incomplete plan transferred data")
            )
            incomplete = [
                {key: value for key, value in expected[0].items() if key != missing}
            ]
            with (
                self.subTest(missing=missing),
                self.assertRaisesRegex(ValueError, "版本固定信息"),
            ):
                gcs.fetch(
                    {
                        **JOB,
                        "recursive": True,
                        "object": "input/",
                        "expected_files": incomplete,
                    },
                    api,
                    self.root / "output",
                )
            api.get.assert_not_called()

    def test_recursive_plan_accepts_reordered_objects(self):
        second_meta = {**META, "name": "input/sub/two.bin"}
        approved = [
            gcs.record(META, "file.bin"),
            gcs.record(second_meta, "sub/two.bin"),
        ]
        expected = [
            {key: item[key] for key in ("path", "size", "generation", "crc32c")}
            for item in approved
        ]
        api = fake_storage()
        api.metadata.return_value = {"items": [second_meta, META]}
        result = gcs.fetch(
            {
                **JOB,
                "recursive": True,
                "object": "input/",
                "expected_files": expected,
                "dry_run": True,
            },
            api,
            self.root,
        )
        self.assertEqual(
            [item["path"] for item in result["files"]], ["sub/two.bin", "file.bin"]
        )

    def test_reject_unsafe_listing(self):
        for key in (
            "other/xyz",
            "input/../danger",
            "input/.cache/hidden",
            "input//abs",
        ):
            api = fake_storage()
            api.metadata.return_value = {"items": [{**META, "name": key}]}
            with self.assertRaises(ValueError):
                gcs.fetch(
                    {**JOB, "recursive": True, "object": "input/"}, api, self.root
                )

    def test_resume_and_pin(self):
        self.part.write_bytes(SAMPLE[:4])
        requests = []
        api = fake_storage(206, SAMPLE[4:], "bytes 4-8/9", requests)
        result = gcs.fetch(JOB, api, self.root)
        self.assertEqual(requests[0][1], {"alt": "media", "generation": "123"})
        self.assertEqual(requests[0][2], 4)
        self.assertEqual(result["download_bytes"], 5)
        self.assertEqual((self.root / "file.bin").read_bytes(), SAMPLE)
        self.assertNotEqual(
            self.part,
            gcs.partial_path(self.part.parent, {**self.item, "generation": "9"}),
        )

    def test_download_rejects_generation_mismatch(self):
        api = fake_storage(generation="999")
        with self.assertRaisesRegex(ValueError, "generation"):
            gcs.fetch(JOB, api, self.root)
        self.assertFalse((self.root / "file.bin").exists())

    def test_cached_crc_mismatch_discards_partial_without_request(self):
        self.part.write_bytes(b"xxxxxxxxx")
        api = fake_storage()
        api.get = Mock(side_effect=AssertionError("corrupt cache reached the network"))
        with self.assertRaisesRegex(ValueError, "CRC32C"):
            gcs.fetch(JOB, api, self.root)
        api.get.assert_not_called()
        self.assertFalse(self.part.exists())
        self.assertFalse((self.root / "file.bin").exists())

    def test_range_rejected_or_ignored(self):
        self.part.write_bytes(b"1234")
        with self.assertRaisesRegex(ValueError, "Content-Range"):
            gcs.fetch(JOB, fake_storage(206, SAMPLE[4:], "bytes 0-4/9"), self.root)
        result = gcs.fetch(JOB, fake_storage(), self.root)
        self.assertEqual(result["download_bytes"], 9)
        self.assertEqual((self.root / "file.bin").read_bytes(), SAMPLE)

    def test_corruption_and_short_reads(self):
        with self.assertRaisesRegex(ValueError, "中断"):
            gcs.fetch(JOB, fake_storage(200, b"1234"), self.root)
        self.assertEqual(self.part.read_bytes(), b"1234")
        with self.assertRaisesRegex(ValueError, "CRC32C"):
            gcs.fetch(JOB, fake_storage(206, b"xxxxx", "bytes 4-8/9"), self.root)
        self.assertFalse(self.part.exists())
        self.assertFalse((self.root / "file.bin").exists())

    def test_zero_length(self):
        api = fake_storage()
        api.metadata.return_value = {**META, "size": "0", "crc32c": "AAAAAA=="}
        gcs.fetch(JOB, api, self.root)
        self.assertEqual((self.root / "file.bin").read_bytes(), b"")

    def test_no_redirect_or_secret(self):
        for code in (302, 401, 403, 404, 429):
            with patch("http.client.HTTPSConnection") as conn:
                conn.return_value.getresponse.return_value.__enter__.return_value.status = code
                api = gcs.Storage("www.googleapis.com", 60, None)
                with self.assertRaisesRegex(RuntimeError, str(code)):
                    api.metadata("/x", {})
                conn.return_value.request.assert_called_once()
                self.assertNotIn(
                    "Authorization",
                    conn.return_value.request.call_args.kwargs["headers"],
                )

    def test_service_isolation(self):
        profile = json.loads((ROOT / "src/scholar_fetch/profiles/v2.json").read_text())
        with patch.object(channel, "prepare"):
            client = channel.Channel(
                self.root, profile, config={"bwrap": "/bin/true"}, service="gcs"
            )
            self.assertEqual(client.profile["domains"], ["www.googleapis.com"])
            self.assertNotIn("www.googleapis.com", profile["domains"])
            with self.assertRaises(ValueError):
                channel.Channel(
                    self.root,
                    {**profile, "gcs_endpoint": "example.org"},
                    config={"bwrap": "/bin/true"},
                    service="gcs",
                )

    def test_cli(self):
        result = sp.run(
            [
                ROOT / "scholar-fetch",
                "gcs",
                "download",
                "gs://sample/test?sig=redacted",
                "--json",
            ],
            check=False,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("redacted", result.stdout.decode())
        self.assertEqual(json.loads(result.stdout)["error"], "ValueError")


if __name__ == "__main__":
    unittest.main(verbosity=2)
