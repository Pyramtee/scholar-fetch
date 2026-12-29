"""Offline tests for packaged documentation and online guide rendering."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import guides


class GuideTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def test_local_page_reads_utf8_without_subprocess(self):
        content = "# 本地文档\ncafé\n"
        (self.base / "README.md").write_text(content, encoding="utf-8")
        with (
            patch.object(guides, "DATA", self.base),
            patch.object(guides.sp, "check_output") as check_output,
        ):
            result = guides.guide("readme")
        self.assertEqual(result, content)
        check_output.assert_not_called()

    def test_list_and_external_links_do_not_start_subprocesses(self):
        with patch.object(guides.sp, "check_output") as check_output:
            pages = guides.guide("list")
            portal = guides.guide("portal")
        self.assertIsInstance(pages, dict)
        self.assertEqual(pages["readme"], str(guides.DATA / "README.md"))
        self.assertEqual(pages["download"], guides.PAGES["download"])
        self.assertEqual(portal, guides.LINKS["portal"])
        check_output.assert_not_called()

    def test_missing_local_and_unknown_pages_fail_without_subprocess(self):
        with (
            patch.object(guides, "DATA", self.base),
            patch.object(guides.sp, "check_output") as check_output,
        ):
            with self.assertRaisesRegex(ValueError, "本地文档未安装"):
                guides.guide("readme")
            with self.assertRaisesRegex(ValueError, "运行 docs 查看可读页面"):
                guides.guide("not-a-page")
        check_output.assert_not_called()

    def test_online_guide_extracts_main_text_links_and_safe_output(self):
        document = """<HTML><BODY>ignored outside
<MAIN class='content'>
<H1>Download &amp; install</H1>
<SCRIPT>script secret</SCRIPT><STYLE>style secret</STYLE>
<SVG><text>svg secret</text></SVG><BUTTON>button secret</BUTTON>
<P>Hello <STRONG>world</STRONG> &mdash; café&nbsp;today.</P>
<UL><LI>One</LI><LI>Two</LI></UL>
<P><A HREF='/guide/faq.html'>FAQ</A>
<A HREF='https://example.test/a?x=1&amp;y=2'>External</A>
<A HREF='#local'>Local</A></P>
<TABLE><TR><TD>Alpha</TD><TD>Beta</TD></TR></TABLE>
<PRE>line one
  line two</PRE>
<P>\x1b[31mRed\x1b[0m\u200b</P>
</MAIN></BODY></HTML>"""
        with patch.object(
            guides.sp, "check_output", return_value=document.encode("utf-8")
        ) as check_output:
            result = guides.guide("download", config={"guide_ip": "192.0.2.10"})
        self.assertIsInstance(result, str)
        self.assertTrue(result.startswith(guides.PAGES["download"] + "\n"))
        for expected in (
            "Download & install",
            "Hello world — café today.",
            "One",
            "Two",
            "FAQ (https://scholartool.scholar.edu.cn/guide/faq.html)",
            "External (https://example.test/a?x=1&y=2)",
            "Local",
            "Alpha",
            "Beta",
            "line one",
            "line two",
            "Red",
        ):
            self.assertIn(expected, result)
        for removed in ("ignored outside", "secret", "\x1b", "\u200b"):
            self.assertNotIn(removed, result)
        command = check_output.call_args.args[0]
        self.assertIn("--resolve", command)
        self.assertIn("scholartool.scholar.edu.cn:443:192.0.2.10", command)
        self.assertEqual(command[-1], guides.PAGES["download"])

    def test_online_guide_without_main_is_rejected(self):
        with patch.object(
            guides.sp, "check_output", return_value=b"<html><body>changed</body></html>"
        ):
            with self.assertRaisesRegex(ValueError, "页面布局已变化"):
                guides.guide("faq")


if __name__ == "__main__":
    unittest.main(verbosity=2)
