"""Download and verify public, pinned artifacts without global configuration changes."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import stat
import subprocess as sp
import tempfile
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
NODE = socket.gethostname().split(".")[0]
CACHE = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "scholar-fetch"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def browser_libs(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return browser dependencies for the selected ScholarTool profile."""

    machine = platform.machine().lower()
    filename = (
        "browser-libs-arm64.json"
        if machine in ("aarch64", "arm64")
        else "browser-libs.json"
    )
    return json.loads((ROOT / "profiles" / filename).read_text())


CURL = [
    shutil.which("curl", path="/usr/sbin:/usr/bin:/sbin:/bin") or "/usr/bin/curl",
    "-q",
    "--proxy",
    "",
    "--noproxy",
    "*",
    "--proto",
    "=https",
    "--connect-timeout",
    "8",
    "--max-time",
    "75",
    "-fsS",
]


def build_env(config: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Build the minimal environment used by child processes."""

    return {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(HOME),
        "LANG": "C.UTF-8",
        "NO_PROXY": "*",
        "no_proxy": "*",
    }


# Backward-compatible name for callers that only need the sanitized environment.
ENV = build_env()


def private(path: Path, create: bool = False) -> Path:
    path = Path(path)
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError(f"需本人所有的 0700 目录 {path}")
    return path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch(
    url: str,
    stream: Any,
    config: Mapping[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> None:
    """Fetch one HTTPS artifact directly, or through an explicitly configured host."""

    config = config or {}
    cmd = [*CURL, "--max-filesize", "134217728", "--", url]
    host = config.get("package_host")
    if host and str(host).lower() != NODE.lower():
        opts = [
            "BatchMode=yes",
            "StrictHostKeyChecking=yes",
            "ProxyCommand=none",
            "ProxyJump=none",
            "ControlPath=none",
            "ClearAllForwardings=yes",
            "ForwardAgent=no",
            "ForwardX11=no",
            "PermitLocalCommand=no",
            "IdentitiesOnly=yes",
            "IdentityAgent=none",
            "ConnectTimeout=8",
        ]
        known_hosts = config.get("known_hosts")
        if known_hosts:
            opts.append(f"UserKnownHostsFile={Path(known_hosts).expanduser()}")
        ssh = shutil.which("ssh", path=ENV["PATH"]) or "/usr/bin/ssh"
        cmd = [
            ssh,
            "-F",
            "/dev/null",
            "-T",
            *["-o" + value for value in opts],
            str(host),
            shlex.join(["env", "-i", "PATH=/usr/bin:/bin", *cmd]),
        ]
    sp.run(
        cmd,
        check=True,
        env=build_env(config),
        stdin=sp.DEVNULL,
        stdout=stream,
        timeout=95,
    )


def package(
    item: Mapping[str, str],
    check: bool = False,
    config: Mapping[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> Path | str:
    config = config or {}
    key = item["sha256"]
    if not isinstance(key, str) or _SHA256_RE.fullmatch(key) is None:
        raise ValueError("包 SHA-256 必须是 64 位小写十六进制摘要")
    cache = private(Path(cache_dir or config.get("cache_dir") or CACHE), True)
    dst = cache / key
    if not check and dst.is_file() and not dst.is_symlink() and sha256(dst) == key:
        return dst
    with tempfile.NamedTemporaryFile(
        dir=cache, prefix=f".{key}.", suffix=".tmp", delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            fetch(item["url"], stream, config=config, cache_dir=cache)
            stream.flush()
            actual = sha256(temp)
            if check:
                return actual
            if actual != key:
                raise ValueError(
                    f"{item['url']} SHA-256 已变化 {actual}，参见 docs/UPGRADE.md"
                )
            os.replace(temp, dst)
            return dst
        finally:
            temp.unlink(missing_ok=True)


def prepare(
    items: Mapping[str, Mapping[str, str]],
    work: Path,
    config: Mapping[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> None:
    """Materialize ScholarTool and helper packages inside a private work directory."""

    config = config or {}
    work = Path(work)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        paths = list(
            pool.map(
                lambda item: package(item, config=config, cache_dir=cache_dir),
                items.values(),
            )
        )
    for name, path in zip(items, paths):
        if name == "scholartool":
            target = work / "tool.bin"
            shutil.copyfile(path, target)
            target.chmod(0o500)
        else:
            dpkg_deb = shutil.which("dpkg-deb", path=ENV["PATH"])
            if not dpkg_deb:
                raise RuntimeError("缺少 dpkg-deb，无法解包 Linux 依赖")
            sp.run(
                [dpkg_deb, "-x", str(path), str(work / "helper")],
                env=build_env(config),
                check=True,
            )
