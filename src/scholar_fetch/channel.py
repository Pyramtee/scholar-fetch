"""ScholarTool activation and disposable download sandboxes."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import re
import socket
import ssl
import subprocess as sp
import sys
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .adapters import get_adapter
from .errors import AuthenticationRequired, ConfigError
from .packages import ROOT, build_env, prepare


def sanitized(value: str) -> str:
    """Make untrusted subprocess output safe for terminals and logs."""

    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    value = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", value)

    def redact(match: re.Match[str]) -> str:
        url = match.group(0)
        try:
            parsed = urlsplit(url)
        except ValueError:
            return f"{url.split(':', 1)[0]}://…"
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        return f"{parsed.scheme}://{host}/…"

    value = re.sub(
        r"(?i)https?://(?:\[[0-9a-f:]+\]|[a-z0-9.-]+)(?::\d+)?\S*",
        redact,
        value,
    )
    return "".join(char for char in value if char.isprintable() or char == "\n")


def _json_object(payload: str, description: str) -> dict[str, Any]:
    try:
        result = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"{description}不是有效 JSON") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"{description}必须是 JSON 对象")
    return result


def _progress_number(event: dict[str, Any], key: str) -> float:
    value = event.get(key)
    if value is None:
        return 0.0
    if isinstance(value, bool):
        raise ValueError("boolean progress value")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid progress value")
    return number


class ProgressView:
    """Render structured progress events on a terminal."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.active = False

    def update(self, event: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(event, dict):
            return
        try:
            done = _progress_number(event, "done")
            total = _progress_number(event, "total")
            speed = _progress_number(event, "speed")
            eta = event.get("eta")
            eta_number = None if eta is None else _progress_number(event, "eta")
            parts = []
            if total > 0:
                parts.append(f"{100 * min(done, total) / total:5.1f}%")
            parts.append(f"{done / 1e6:.1f}/{total / 1e6:.1f} MB")
            if speed > 0:
                parts.append(f"{speed / 1e6:.1f} MB/s")
            if eta_number is not None:
                parts.append(f"ETA {eta_number:.0f}s")
            print("\r" + "  ".join(parts), end="", file=sys.stderr, flush=True)
        except (OSError, OverflowError, TypeError, ValueError):
            self.enabled = False
            return
        self.active = True

    def close(self) -> None:
        if self.active:
            try:
                print(file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
            finally:
                self.active = False


class Channel:
    def __init__(
        self,
        work: Path,
        profile: dict[str, Any],
        config: Mapping[str, Any],
        debug: bool = False,
        service: str = "hf",
    ) -> None:
        self.work = Path(work)
        self.adapter = get_adapter(service)
        self.service = self.adapter.name
        self.config = dict(config)
        if not self.config.get("bwrap"):
            raise ConfigError(
                "未找到 Bubblewrap，请安装 bwrap 或在 site.json 中配置路径"
            )
        if self.adapter.runtime == "hf" and not self.config.get("hf_prefix"):
            from .runtime import ensure_hf_runtime

            self.config["hf_prefix"] = str(ensure_hf_runtime(self.config))
        self.env = build_env(config)
        if self.adapter.endpoint_key:
            host = profile.get(self.adapter.endpoint_key)
            if (
                self.adapter.allowed_endpoints
                and host not in self.adapter.allowed_endpoints
            ):
                raise ValueError(f"版本配置缺少受支持的 {self.adapter.endpoint_key}")
            self.host = str(host or self.adapter.default_host)
            profile = {**profile, "domains": [self.host]}
        else:
            self.host = self.adapter.default_host
            domains = list(profile.get("domains", []))
            if self.host not in domains:
                domains.append(self.host)
            profile = {**profile, "domains": domains}
        self.profile = profile
        self.debug = debug
        self.selected: dict[str, Any] | None = None
        (self.work / "profile.json").write_text(json.dumps(profile))
        (self.work / "site.json").write_text(json.dumps(self.config, default=str))
        self.trace("准备 ScholarTool profile " + str(profile["version"]))
        prepare(profile["packages"], self.work, config=self.config)

    def trace(self, message: str) -> None:
        if self.debug:
            print(message, file=sys.stderr, flush=True)

    def _max_log_bytes(self) -> int:
        limit = self.config.get("max_log_bytes", 16 * 1024 * 1024)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("max_log_bytes 必须是正整数")
        return limit

    def _read_log(self, path: Path) -> str:
        limit = self._max_log_bytes()
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > limit:
                stream.seek(-limit, 2)
                data = stream.read()
                return "[日志已截断]\n" + data.decode(errors="replace")
            return stream.read().decode(errors="replace")

    def run(self, mode: str, ips: list[str] | None = None) -> str:
        ips = sorted(set(ips or self.profile["doh_ips"]))
        self.trace(f"[{mode}] tcp/443 {', '.join(ips)}")
        cmd = [
            sys.executable,
            "-I",
            str(ROOT / "sandbox" / "net.py"),
            mode,
            *ips,
        ]
        child = sp.Popen(
            cmd,
            cwd=self.work,
            env=self.env,
            stdin=sp.DEVNULL,
            stderr=sp.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        view = ProgressView(sys.stderr.isatty() and not self.config.get("quiet", False))
        try:
            if child.stderr is not None:
                for line in child.stderr:
                    if line.startswith("PROGRESS "):
                        try:
                            view.update(json.loads(line[8:]))
                        except (ValueError, TypeError):
                            pass
                    elif self.debug and not self.config.get("quiet", False):
                        print(sanitized(line.rstrip("\n")), file=sys.stderr, flush=True)
            returncode = child.wait()
        finally:
            view.close()
            if child.poll() is None:
                try:
                    child.terminate()
                except ProcessLookupError:
                    pass
                child.wait()
            if child.stderr is not None:
                child.stderr.close()
        path = self.work / (mode + ".log")
        if not path.is_file():
            raise RuntimeError(
                f"{mode} 沙箱启动失败 ({returncode})，运行 doctor 检查用户命名空间和 slirp4netns"
            )
        log = self._read_log(path)
        if returncode:
            tail = "\n".join(
                line for line in log.splitlines() if not line.startswith("CONFIG ")
            )
            detail = sanitized(tail)
            raise RuntimeError(
                f"{mode} 失败 ({returncode})\n"
                + detail[-(4000 if self.debug else 650) :]
            )
        return log

    def activate(self) -> dict[str, str]:
        log = self.run("activate")
        lines = [line[7:] for line in log.splitlines() if line.startswith("CONFIG ")]
        if len(lines) != 1:
            raise RuntimeError(
                "未获得配置，检查 tool help 和配置中的 activation、ca_file"
            )
        self.selected = validate(json.loads(lines[0]), self.profile, self.host)
        self.trace(f"域名映射 {self.selected['targets']}")
        return self.selected["targets"]

    def status(self) -> str:
        """Return ready, or raise AuthenticationRequired for a TLS interception."""

        if not self.selected:
            raise RuntimeError("通道尚未激活")
        host = self.host
        address = self.selected["targets"][host]
        system_ca = self.config.get("ca_bundle") or "/etc/ssl/certs/ca-certificates.crt"
        context = ssl.create_default_context(cafile=system_ca)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(
            cadata=base64.b64decode(self.selected["trust"]).decode("ascii")
        )
        try:
            with (
                socket.create_connection((address, 443), timeout=10) as connection,
                context.wrap_socket(connection, server_hostname=host) as tls,
            ):
                self.trace(f"{host} {address} {tls.version()}")
                return "ready"
        except ssl.SSLCertVerificationError as exc:
            raise AuthenticationRequired(
                f"TLS 校验未通过，可能需要校园认证 ({exc.verify_message})"
            ) from exc

    def check_auth_endpoint(self, hostname: str) -> bool:
        """Verify that the intercepted endpoint is the expected campus identity page."""

        if not self.selected:
            raise RuntimeError("通道尚未激活")
        address = self.selected["targets"][self.host]
        system_ca = self.config.get("ca_bundle") or "/etc/ssl/certs/ca-certificates.crt"
        probe = sp.run(
            [
                "/usr/bin/openssl",
                "s_client",
                "-brief",
                "-connect",
                f"{address}:443",
                "-servername",
                self.host,
                "-verify_hostname",
                hostname,
                "-verify_return_error",
                "-CAfile",
                system_ca,
                "-no_CApath",
                "-no_CAstore",
            ],
            env=self.env,
            stdin=sp.DEVNULL,
            capture_output=True,
            check=False,
            timeout=12,
        )
        return probe.returncode == 0 and b"Verification: OK" in probe.stderr

    def detect_portal(self) -> dict[str, Any]:
        """Probe the intercepted endpoint for a campus portal without submitting data."""

        if not self.selected:
            raise RuntimeError("通道尚未激活")
        request = {
            "host": self.host,
            "address": self.selected["targets"][self.host],
            "ca_file": self.config.get("ca_bundle")
            or "/etc/ssl/certs/ca-certificates.crt",
            "trust": self.selected["trust"],
        }
        (self.work / "portal.json").write_text(json.dumps(request))
        log = self.run("detect", self.selected["targets"].values())
        line = next(
            (
                line[7:]
                for line in reversed(log.splitlines())
                if line.startswith("PORTAL ")
            ),
            None,
        )
        if not line:
            raise RuntimeError("校园门户探测未返回结果")
        return _json_object(line, "校园门户探测结果")

    def download(self, job: dict[str, Any], stage: Path) -> dict[str, Any]:
        if not self.selected:
            raise RuntimeError("通道尚未激活")
        adapter_mount, adapter_top_level = self.adapter.module_mount()
        request = {
            **self.selected,
            "job": job,
            "timeout": self.config["http_timeout"],
            "max_log_bytes": self._max_log_bytes(),
            "adapter_path": str(self.adapter.module_file()),
            "adapter_mount_path": str(adapter_mount),
            "adapter_top_level": adapter_top_level,
            "adapter_module": self.adapter.module,
            "adapter_root": "/adapter-root",
            "adapter_runtime": self.adapter.runtime,
        }
        if self.adapter.runtime == "hf":
            prefix = self.config.get("hf_prefix")
            if not prefix:
                raise RuntimeError(
                    "HF 通道需要可用的 Python 环境，请运行 doctor --service hf"
                )
            request["python"] = (
                (Path(prefix).expanduser() / "bin/python3").resolve().name
            )
        request["service"] = self.service
        (self.work / "selected.json").write_text(json.dumps(request))
        (self.work / "output.path").write_text(str(stage))
        log = self.run("fetch", self.selected["targets"].values())
        line = next(
            (
                line[7:]
                for line in reversed(log.splitlines())
                if line.startswith("RESULT ")
            ),
            None,
        )
        if not line:
            raise RuntimeError(f"下载未返回结果，请检查 {self.service}_adapter.py")
        return _json_object(line, "下载结果")


def validate(
    conf: dict[str, Any], profile: dict[str, Any], required_host: str = "huggingface.co"
) -> dict[str, Any]:
    domains = profile["domains"]
    if required_host not in domains:
        raise ValueError(f"缺少 {required_host}，检查 ScholarTool 支持列表和映射格式")
    configured_targets = conf["targets"]
    missing = [host for host in domains if host not in configured_targets]
    if missing:
        raise ValueError(
            f"缺少 {', '.join(missing)}，检查 ScholarTool 支持列表和映射格式"
        )
    targets = {host: configured_targets[host] for host in domains}
    networks = [
        ipaddress.IPv4Network(network) for network in profile["gateway_networks"]
    ]
    for host, address in targets.items():
        ip = ipaddress.IPv4Address(address)
        if (
            not ip.is_global
            or ip.is_multicast
            or not any(ip in net for net in networks)
        ):
            raise ValueError(
                f"{host} 地址变化 {ip}，请核对 profile，参见 docs/UPGRADE.md"
            )
    ca = base64.b64decode(conf["trust"], validate=True)
    blocks = re.findall(
        rb"-----BEGIN CERTIFICATE-----\s+([a-zA-Z0-9+=/\s]+?)-----END CERTIFICATE-----",
        ca,
    )
    certs = [
        base64.b64decode(re.sub(rb"\s+", b"", block), validate=True) for block in blocks
    ]
    pins = sorted(hashlib.sha256(cert).hexdigest() for cert in certs)
    if not pins or pins != sorted(profile["ca_der_sha256"]):
        raise ValueError(f"证书指纹变化 {pins}，请核对来源，参见 docs/UPGRADE.md")
    pem = "".join(ssl.DER_cert_to_PEM_cert(cert) for cert in certs)
    return {"targets": targets, "trust": base64.b64encode(pem.encode()).decode()}
