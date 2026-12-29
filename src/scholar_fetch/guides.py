"""Show packaged documentation or live ScholarTool guides on demand."""

from __future__ import annotations

import re
import subprocess as sp
from html.parser import HTMLParser
from typing import Any, Mapping
from urllib.parse import urljoin

from .packages import CURL, ROOT, build_env

GUIDE = "https://scholartool.scholar.edu.cn/guide/"
PAGES = {
    key: GUIDE + key + ".html"
    for key in ("download", "linux", "examples", "faq", "off", "support")
}
DATA = ROOT / "data" / "docs"
LOCAL = {
    "readme": "README.md",
    "readme-zh": "README.zh-CN.md",
    "agent": "AGENTS.md",
    "gcs": "GCS.md",
    "debug": "DEBUG.md",
    "upgrade": "UPGRADE.md",
    "design": "DESIGN.md",
    "campus": "CAMPUS.md",
    "install": "INSTALL.md",
    "install-en": "INSTALL_EN.md",
    "campus-en": "CAMPUS_EN.md",
    "quickstart-en": "QUICKSTART_EN.md",
    "quickstart-zh": "QUICKSTART_ZH.md",
    "supported-sources": "SUPPORTED_SOURCES.md",
    "multi-connection": "MULTI_CONNECTION.md",
    "multi-connection-zh": "MULTI_CONNECTION_ZH.md",
    "state": "STATE.md",
    "state-zh": "STATE_ZH.md",
    "plans": "PLANS.md",
    "plans-zh": "PLANS_ZH.md",
    "releasing": "RELEASING.md",
    "sandbox-ci": "SANDBOX_CI.md",
    "testing": "TESTING.md",
    "providers": "PROVIDERS.md",
    "provider-plugins": "PROVIDER_PLUGINS.md",
    "adapter-plugins": "ADAPTER_PLUGINS.md",
    "credentials": "CREDENTIALS.md",
    "runtime": "RUNTIME.md",
    "threat-model": "THREAT_MODEL.md",
    "json": "JSON.md",
}
LINKS = {
    "portal": "https://scholar.edu.cn/client-application-download",
    "gcs-api": "https://docs.cloud.google.com/storage/docs/json_api/v1/objects/get",
    "gcs-list": "https://docs.cloud.google.com/storage/docs/json_api/v1/objects/list",
    "hf-cli": "https://huggingface.co/docs/huggingface_hub/en/guides/cli",
    "hf-api": "https://huggingface.co/docs/huggingface_hub/en/package_reference/file_download",
    "hf-env": "https://huggingface.co/docs/huggingface_hub/en/package_reference/environment_variables",
}


_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }
)
_BREAK_TAGS = _BLOCK_TAGS | {"td", "th"}
_SKIP_TAGS = frozenset({"button", "script", "style", "svg"})


class _GuideHTMLParser(HTMLParser):
    """Extract readable text from the guide's main element."""

    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.url = url
        self.parts: list[str] = []
        self._main_depth = 0
        self._found_main = False
        self._skipped: list[str] = []
        self._links: list[str | None] = []
        self._pre_depth = 0

    @property
    def found_main(self) -> bool:
        return self._found_main

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skipped.append(tag)
            return
        if self._skipped:
            return
        if tag == "main":
            self._main_depth += 1
            self._found_main = True
            return
        if not self._main_depth:
            return
        if tag == "pre":
            self._pre_depth += 1
        elif tag == "a":
            self._links.append(dict(attrs).get("href"))
        if tag in _BREAK_TAGS:
            self._newline()

    def handle_endtag(self, tag: str) -> None:
        if self._skipped:
            if tag in self._skipped:
                index = len(self._skipped) - 1 - self._skipped[::-1].index(tag)
                del self._skipped[index:]
            return
        if tag == "main":
            if self._main_depth:
                self._main_depth -= 1
            return
        if not self._main_depth:
            return
        if tag == "pre" and self._pre_depth:
            self._pre_depth -= 1
        elif tag == "a" and self._links:
            href = self._links.pop()
            if href is not None:
                href = href.strip()
                if href and not href.startswith("#"):
                    self.parts.append(f" ({urljoin(self.url, href)})")
        if tag in _BREAK_TAGS:
            self._newline()

    def handle_data(self, data: str) -> None:
        if not self._main_depth or self._skipped:
            return
        self.parts.append(data if self._pre_depth else re.sub(r"\s+", " ", data))


def _guide_text(data: str, url: str) -> str:
    parser = _GuideHTMLParser(url)
    try:
        parser.feed(data)
        parser.close()
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"页面布局已变化，请检查 {url}") from exc
    if not parser.found_main:
        raise ValueError(f"页面布局已变化，请检查 {url}")
    clean = "".join(parser.parts).replace("\u200b", "")
    return _terminal_safe(
        url
        + "\n"
        + "\n".join(line.strip() for line in clean.splitlines() if line.strip())
    )


def _terminal_safe(value: str) -> str:
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    value = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", value)
    return "".join(char for char in value if char.isprintable() or char == "\n")


def guide(page: str, config: Mapping[str, Any] | None = None) -> str | dict[str, str]:
    if page == "list":
        return {
            **{key: str(DATA / value) for key, value in LOCAL.items()},
            **PAGES,
            **LINKS,
        }
    if page in LOCAL:
        path = DATA / LOCAL[page]
        if not path.is_file():
            raise ValueError(f"本地文档未安装：{page}")
        return path.read_text(encoding="utf-8")
    if page in LINKS:
        return LINKS[page]
    if page not in PAGES:
        raise ValueError("运行 docs 查看可读页面")
    config = config or {}
    url = PAGES[page]
    arguments = [*CURL, "--max-filesize", "3000000"]
    if config.get("guide_ip"):
        arguments += [
            "--resolve",
            "scholartool.scholar.edu.cn:443:" + str(config["guide_ip"]),
        ]
    data = sp.check_output(
        [*arguments, url], env=build_env(config), timeout=80
    ).decode()
    return _guide_text(data, url)
