"""Credential-free campus portal detection.

The channel owns the sandboxed request.  This module only consumes its
JSON-safe result and never logs or returns page bodies, headers, or cookies.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from ..errors import ConfigError

_REDIRECT_KEYS = ("redirect_chain", "redirects", "chain", "history", "url_chain")
_URL_KEYS = ("final_url", "url", "portal_url", "target_url", "final")
_HOST_KEYS = ("final_host", "host", "hostname", "target_host")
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
_MAX_CHAIN_ITEMS = 32


def _query_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _signed_query(query: str) -> bool:
    if not query:
        return False
    try:
        pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=128)
    except ValueError:
        return True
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
            return True
    return False


def _canonical_host(host: str) -> str:
    host = host.rstrip(".").lower()
    if not host or any(char in host for char in "/\\@?#[]%"):
        raise ConfigError("门户检测返回了无效的主机名")
    if ":" in host:
        try:
            import ipaddress

            return str(ipaddress.IPv6Address(host))
        except ValueError:
            raise ConfigError("门户检测返回了无效的主机名") from None
    try:
        canonical = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise ConfigError("门户检测返回了无效的主机名") from None
    if not re.fullmatch(r"[a-z0-9._-]+", canonical):
        raise ConfigError("门户检测返回了无效的主机名")
    return canonical


def _safe_url(value: Any, field: str = "门户 URL") -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigError(f"{field} 必须是非空 HTTPS URL")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ConfigError(f"{field} 包含无效字符")
    if "\\" in value:
        raise ConfigError(f"{field} 包含无效字符")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ConfigError(f"{field} 无效") from None
    if parsed.scheme.lower() != "https" or not hostname:
        raise ConfigError(f"{field} 必须是 HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"{field} 不能包含用户信息")
    if _signed_query(parsed.query):
        raise ConfigError(f"{field} 不能包含签名查询参数")
    host = _canonical_host(hostname)
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError(f"{field} 的端口无效")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != 443:
        netloc = f"{netloc}:{port}"
    return urlunsplit(("https", netloc, parsed.path or "/", "", ""))


def _host_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError("门户检测返回了无效的主机名")
    if "://" in value:
        return _safe_url(value, "门户主机")
    return _safe_url(f"https://{value}/", "门户主机")


def _item_url(item: Any, base: str | None = None) -> str | None:
    if isinstance(item, str):
        value = urljoin(base, item) if base else item
        return _safe_url(value, "门户重定向 URL")
    if isinstance(item, Mapping):
        for key in (*_URL_KEYS, "location", "target"):
            if item.get(key) is not None:
                value = item[key]
                if base and isinstance(value, str):
                    value = urljoin(base, value)
                return _safe_url(value, "门户重定向 URL")
        for key in _HOST_KEYS:
            if item.get(key) is not None:
                return _host_url(item[key])
    return None


def _chain_values(raw: Any) -> list[Any]:
    if not isinstance(raw, Mapping):
        return []
    for key in _REDIRECT_KEYS:
        value = raw.get(key)
        if isinstance(value, str):
            return [value]
        if isinstance(value, Mapping):
            nested = value.get("urls") or value.get("chain") or value.get("redirects")
            if isinstance(nested, list):
                return nested
            return [value]
        if isinstance(value, list):
            return value
    return []


def _status_value(raw: Mapping[str, Any]) -> int | None:
    value = raw.get("status")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 100 <= value <= 599 else None


def _provider_for_host(host: str) -> tuple[str, str]:
    if host == "fudan.edu.cn" or host.endswith(".fudan.edu.cn"):
        return "fudan", "已识别复旦校园认证入口"
    return "manual", "未识别自动 provider，建议使用 manual 手动认证"


def detect_portal(channel: Any, config: Mapping[str, Any]) -> dict[str, Any]:
    """Detect a portal through ``channel.detect_portal`` without credentials.

    The returned dictionary contains only validated URLs, hostnames, an HTTP
    status, and a provider recommendation.  Query strings and fragments are
    removed from output, and unexpected channel errors are reduced to a
    generic message so page content cannot escape through diagnostics.
    """

    if not isinstance(config, Mapping):
        raise ConfigError("配置必须是 JSON 对象")
    detect = getattr(channel, "detect_portal", None)
    if not callable(detect):
        raise ConfigError("当前通道不支持校园门户检测")
    try:
        raw = detect()
    except Exception:
        raise ConfigError("校园门户检测失败，请运行 doctor 检查通道") from None

    if isinstance(raw, str):
        final_url = _safe_url(raw)
        chain = [final_url]
        hosts: list[str] = []
        status = None
    elif isinstance(raw, list):
        values = raw
        if not values:
            raise ConfigError("校园门户检测未返回重定向链")
        if len(values) > _MAX_CHAIN_ITEMS:
            raise ConfigError("校园门户检测返回的重定向链过长")
        chain = []
        base = None
        for item in values:
            url = _item_url(item, base)
            if url is None:
                raise ConfigError("校园门户检测返回了无效的重定向项")
            chain.append(url)
            base = url
        final_url = chain[-1]
        hosts = []
        status = None
    elif isinstance(raw, Mapping):
        values = _chain_values(raw)
        initial = raw.get("initial_url") or raw.get("requested_url")
        if initial is not None:
            values = [_safe_url(initial, "门户初始 URL"), *values]
        if len(values) > _MAX_CHAIN_ITEMS:
            raise ConfigError("校园门户检测返回的重定向链过长")
        chain = []
        base = None
        for item in values:
            url = _item_url(item, base)
            if url is None:
                raise ConfigError("校园门户检测返回了无效的重定向项")
            chain.append(url)
            base = url

        final_key = next((key for key in _URL_KEYS if raw.get(key)), None)
        final_value = raw.get(final_key) if final_key is not None else None
        if final_value is None:
            final_key = next((key for key in _HOST_KEYS if raw.get(key)), None)
            final_value = raw.get(final_key) if final_key is not None else None
        if final_value is not None:
            if final_key in _HOST_KEYS:
                final_url = _host_url(final_value)
            else:
                final_url = _item_url(final_value, base) or _safe_url(final_value)
        elif chain:
            final_url = chain[-1]
        else:
            raise ConfigError("校园门户检测未返回最终门户地址")

        raw_hosts = raw.get("hosts")
        if isinstance(raw_hosts, str):
            raw_hosts = [raw_hosts]
        if not isinstance(raw_hosts, list):
            raw_hosts = []
        hosts = []
        for host in raw_hosts:
            url = _host_url(host)
            hosts.append(urlsplit(url).hostname or "")
        status = _status_value(raw)
    else:
        raise ConfigError("校园门户检测返回了无效结果")

    if len(chain) > _MAX_CHAIN_ITEMS:
        raise ConfigError("校园门户检测返回的重定向链过长")
    if final_url not in chain:
        chain.append(final_url)
    for url in chain:
        host = urlsplit(url).hostname
        if host and host not in hosts:
            hosts.append(host)
    final_host = urlsplit(final_url).hostname or ""
    if final_host not in hosts:
        hosts.append(final_host)
    provider, reason = _provider_for_host(final_host)
    auth_required = (
        raw.get("auth_required") is True if isinstance(raw, Mapping) else False
    )
    result = {
        "schema_version": 1,
        "recommended_portal_url": final_url,
        "recommended_provider": provider,
        "provider": provider,
        "provider_reason": reason,
        "final_url": final_url,
        "final_host": final_host,
        "hosts": hosts,
        "redirect_chain": chain,
        "status": status,
    }
    if auth_required:
        result.update(
            auth_required=True,
            reason="tls_verification",
            next_command="scholar-fetch auth login --json",
            message="HTTPS 证书提示需要校园认证；登录后再运行 scholar-fetch campus detect",
        )
    if isinstance(raw, Mapping) and raw.get("redirect_not_followed") is True:
        result.update(
            redirect_not_followed=True,
            message="检测到跨主机重定向；已返回目标地址，但未在沙箱中请求该主机",
        )
    return result


__all__ = ["detect_portal"]
