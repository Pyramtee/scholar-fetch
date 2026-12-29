"""Issue one credential-free HTTPS portal probe inside an existing sandbox.

This helper is intentionally standard-library-only so it can be mounted into
the private Bubblewrap environment.  It never reads response bodies, sends
cookies, or prints URLs containing query strings.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import ipaddress
import json
import os
import re
import ssl
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qsl, urljoin, urlsplit, urlunsplit

MAX_REDIRECTS = 3
MAX_INPUT_BYTES = 65536
MAX_CA_BYTES = 65536
_DEFAULT_TIMEOUT = 10.0
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_SIGNED_QUERY_KEYS = {
    "accesskey",
    "accesskeyid",
    "apikey",
    "auth",
    "authorization",
    "awsaccesskeyid",
    "clientsecret",
    "credential",
    "credentials",
    "key",
    "password",
    "passwd",
    "relaystate",
    "samlresponse",
    "secret",
    "secretkey",
    "securitytoken",
    "sig",
    "signature",
    "signatures",
    "signaturevalue",
    "token",
    "xamzcredential",
    "xamzsecuritytoken",
    "xamzsignature",
}
_USER_AGENT = "scholar-fetch-portal-probe"
_DEFAULT_INPUT_PATH = Path("/portal.json")


class PortalProbeError(ValueError):
    """A safe, user-facing portal probe failure."""


class PortalCertificateError(PortalProbeError):
    """The intercepted endpoint requires authentication before TLS can verify."""


def _query_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _reject_signed_query(query: str) -> None:
    if not query:
        return
    try:
        pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=128)
    except ValueError:
        raise PortalProbeError("门户 URL 的查询参数无效") from None
    for key, _value in pairs:
        normalized = _query_key(key)
        if (
            normalized in _SIGNED_QUERY_KEYS
            or normalized.startswith("xamz")
            or normalized.endswith("signature")
            or normalized.endswith("securitytoken")
            or normalized.endswith("accesstoken")
            or normalized.endswith("refreshtoken")
            or normalized.endswith("token")
        ):
            raise PortalProbeError("门户 URL 不能包含签名查询参数")


def _canonical_host(host: str) -> str:
    host = host.rstrip(".").lower()
    if not host or any(char in host for char in "/\\@?#[]%"):
        raise PortalProbeError("门户 URL 的主机名无效")
    if ":" in host:
        try:
            return str(ipaddress.IPv6Address(host))
        except ValueError:
            raise PortalProbeError("门户 URL 的主机名无效") from None
    try:
        canonical = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise PortalProbeError("门户 URL 的主机名无效") from None
    if not re.fullmatch(r"[a-z0-9._-]+", canonical):
        raise PortalProbeError("门户 URL 的主机名无效")
    return canonical


def _validate_url(value: Any) -> SplitResult:
    if not isinstance(value, str) or not value or value != value.strip():
        raise PortalProbeError("门户 URL 必须是非空 HTTPS URL")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise PortalProbeError("门户 URL 包含无效字符")
    if "\\" in value:
        raise PortalProbeError("门户 URL 包含无效字符")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise PortalProbeError("门户 URL 无效") from None
    if parsed.scheme.lower() != "https" or not host:
        raise PortalProbeError("门户探测只允许 HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise PortalProbeError("门户 URL 不能包含用户信息")
    _canonical_host(host)
    if port is not None and not 1 <= port <= 65535:
        raise PortalProbeError("门户 URL 的端口无效")
    _reject_signed_query(parsed.query)
    return parsed


def _public_url(parsed: SplitResult) -> str:
    host = _canonical_host(parsed.hostname or "")
    netloc = f"[{host}]" if ":" in host else host
    if parsed.port is not None and parsed.port != 443:
        netloc = f"{netloc}:{parsed.port}"
    return urlunsplit(("https", netloc, parsed.path or "/", "", ""))


def _extract_target(selected: Any) -> str:
    if isinstance(selected, str):
        return selected
    if isinstance(selected, list):
        if len(selected) == 1:
            return _extract_target(selected[0])
        raise PortalProbeError("门户探测目标不明确")
    if not isinstance(selected, Mapping):
        raise PortalProbeError("门户探测目标无效")

    for key in ("portal_url", "url", "target_url", "final_url"):
        value = selected.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("target", "selected"):
        if key in selected:
            return _extract_target(selected[key])

    targets = selected.get("targets")
    host = next(
        (
            selected[key]
            for key in ("host", "hostname", "target_host")
            if isinstance(selected.get(key), str) and selected[key]
        ),
        None,
    )
    if isinstance(targets, Mapping):
        if host is None and len(targets) == 1:
            host = next(iter(targets))
        if isinstance(host, str) and host:
            value = targets.get(host)
            if isinstance(value, str) and value.lower().startswith("https://"):
                return value
            return f"https://{host}/"
    if isinstance(host, str) and host:
        return f"https://{host}/"
    raise PortalProbeError("门户探测目标不明确")


def _ssl_context(
    selected: Any, context: ssl.SSLContext | None, ca_file: str | None
) -> ssl.SSLContext:
    if context is not None:
        # Test doubles may omit SSL attributes, but a real caller-provided
        # context must not be able to disable certificate or hostname checks.
        if isinstance(context, ssl.SSLContext):
            if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
                raise PortalProbeError("门户 HTTPS 探测必须验证证书和主机名")
            if context.minimum_version < ssl.TLSVersion.TLSv1_2:
                context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context
    selected_ca = None
    trust = None
    if isinstance(selected, Mapping):
        value = selected.get("ca_file") or selected.get("cafile")
        if isinstance(value, str) and value:
            selected_ca = value
        value = selected.get("trust")
        if isinstance(value, str) and value:
            trust = value
    cafile = ca_file or selected_ca or os.environ.get("SSL_CERT_FILE")
    try:
        if trust and not cafile:
            if len(trust) > MAX_CA_BYTES * 2:
                raise PortalProbeError("门户 CA 数据过大")
            pem = base64.b64decode(trust, validate=True)
            if len(pem) > MAX_CA_BYTES:
                raise PortalProbeError("门户 CA 数据过大")
            context = ssl.create_default_context(cadata=pem.decode("ascii"))
        else:
            context = ssl.create_default_context(cafile=cafile)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context
    except PortalProbeError:
        raise
    except (OSError, UnicodeError, ValueError, binascii.Error):
        raise PortalProbeError("无法加载门户 HTTPS CA") from None


def _request_target(parsed: SplitResult) -> str:
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return target


def _get_once(
    url: str, timeout: float, context: ssl.SSLContext
) -> tuple[int, str | None]:
    parsed = _validate_url(url)
    host = _canonical_host(parsed.hostname or "")
    connection = http.client.HTTPSConnection(
        host, parsed.port or 443, timeout=timeout, context=context
    )
    try:
        connection.request(
            "GET",
            _request_target(parsed),
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "User-Agent": _USER_AGENT,
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        # Only the status and Location are needed.  In particular, do not read
        # the body: it may contain session identifiers or private page content.
        return response.status, response.getheader("Location")
    except PortalProbeError:
        raise
    except ssl.SSLCertVerificationError:
        raise PortalCertificateError("HTTPS 证书校验失败，可能需要校园认证") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise PortalProbeError(f"HTTPS 门户探测失败 ({type(exc).__name__})") from None
    finally:
        connection.close()


def probe(
    selected: Any,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    context: ssl.SSLContext | None = None,
    ca_file: str | None = None,
) -> dict[str, Any]:
    """Probe a selected target, following at most three safe redirects."""

    try:
        timeout_value = float(timeout)
    except (TypeError, ValueError):
        raise PortalProbeError("门户探测超时必须是数字") from None
    if not 0 < timeout_value <= 120:
        raise PortalProbeError("门户探测超时必须在 0 到 120 秒之间")
    current = _extract_target(selected)
    tls = _ssl_context(selected, context, ca_file)
    hosts: list[str] = []

    for followed in range(MAX_REDIRECTS + 1):
        parsed = _validate_url(current)
        host = _canonical_host(parsed.hostname or "")
        if host not in hosts:
            hosts.append(host)
        try:
            status, location = _get_once(current, timeout_value, tls)
        except PortalCertificateError:
            # Do not disable certificate verification or follow an untrusted
            # redirect.  Return the safe requested URL so the CLI can direct
            # the user to authenticate and retry detection.
            return {
                "final_url": _public_url(parsed),
                "hosts": hosts,
                "status": None,
                "auth_required": True,
                "reason": "tls_verification",
            }
        if status not in _REDIRECT_STATUSES or not location:
            return {
                "final_url": _public_url(parsed),
                "hosts": hosts,
                "status": status,
            }
        if followed == MAX_REDIRECTS:
            raise PortalProbeError("门户探测超过 3 个重定向")
        current = urljoin(current, location)
        # Validate before the next loop iteration can issue a request.
        next_parsed = _validate_url(current)
        next_host = _canonical_host(next_parsed.hostname or "")
        if (next_host, next_parsed.port or 443) != (host, parsed.port or 443):
            # The private sandbox deliberately has no general DNS resolver.
            # Return the sanitized cross-host target instead of attempting a
            # request that could only fail or require expanding the firewall.
            if next_host not in hosts:
                hosts.append(next_host)
            return {
                "final_url": _public_url(next_parsed),
                "hosts": hosts,
                "status": status,
                "redirect_not_followed": True,
            }
    raise PortalProbeError("门户探测失败")


def _read_input(argv: list[str]) -> Any:
    if len(argv) > 1:
        raise PortalProbeError("用法: portal_probe.py [selected-target-json]")
    if not argv:
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if not data and _DEFAULT_INPUT_PATH.is_file():
            try:
                data = _DEFAULT_INPUT_PATH.read_bytes()
            except OSError:
                raise PortalProbeError("无法读取门户探测目标") from None
    else:
        value = argv[0]
        if value.lower().startswith(("https://", "http://")):
            return value
        try:
            data = value.encode("utf-8")
            json.loads(data)
        except (UnicodeError, ValueError):
            try:
                data = Path(value).read_bytes()
            except OSError:
                raise PortalProbeError("无法读取门户探测目标") from None
    if len(data) > MAX_INPUT_BYTES:
        raise PortalProbeError("门户探测目标过大")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise PortalProbeError("门户探测目标不是有效 JSON") from None


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    try:
        selected = _read_input(arguments)
        result = probe(selected)
    except PortalProbeError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2
    except Exception:
        # Never expose child output, page data, or URL query strings.
        sys.stderr.write("门户探测失败\n")
        return 2
    prefix = "PORTAL " if not arguments and _DEFAULT_INPUT_PATH.is_file() else ""
    payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(prefix + payload + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
