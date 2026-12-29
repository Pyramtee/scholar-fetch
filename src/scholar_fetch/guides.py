"""Show packaged documentation or live ScholarTool guides on demand."""

from __future__ import annotations

import html
import re
import subprocess as sp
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
    "state": "STATE.md",
    "state-zh": "STATE_ZH.md",
    "plans": "PLANS.md",
    "plans-zh": "PLANS_ZH.md",
    "releasing": "RELEASING.md",
    "sandbox-ci": "SANDBOX_CI.md",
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
        return path.read_text()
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
    main = re.search(r"<main\b[^>]*>(.*?)</main>", data, re.DOTALL)
    if not main:
        raise ValueError(f"页面布局已变化，请检查 {url}")
    body = re.sub(
        r"<(style|script|svg|button)\b[^>]*>.*?</\1>", "", main[1], flags=re.DOTALL
    )
    body = re.sub(
        r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        lambda match: (
            match[2]
            + (
                " (" + urljoin(url, match[1]) + ")"
                if not match[1].startswith("#")
                else ""
            )
        ),
        body,
        flags=re.DOTALL,
    )
    body = re.sub(r"</(?:p|h\d|li|tr|pre|div)>|<br\s*/?>", "\n", body)
    clean = html.unescape(re.sub(r"<[^>]*>", "", body)).replace("\u200b", "")
    return _terminal_safe(
        url
        + "\n"
        + "\n".join(line.strip() for line in clean.splitlines() if line.strip())
    )
