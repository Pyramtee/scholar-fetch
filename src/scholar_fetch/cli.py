"""Command-line interface for scholar-fetch."""

from __future__ import annotations

import argparse
import json
import os
import resource
import signal
import subprocess as sp
import sys
import tempfile
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from . import auth, gcs_adapter, guides, output
from .adapters import get_adapter, list_adapters
from .campus import get_provider, list_providers
from .channel import Channel, sanitized
from .config import config_init, load_config, load_profile, validate_config
from .errors import (
    AuthenticationRequired,
    AuthStateError,
    ChecksumMismatch,
    ConfigError,
    OutputConflict,
    ScholarFetchError,
)
from .packages import ENV, package


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        if "--json" in sys.argv:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "error": "UsageError",
                        "code": "usage_error",
                        "detail": message,
                    },
                    ensure_ascii=False,
                )
            )
            raise SystemExit(2)
        super().error(message)


def parser() -> argparse.ArgumentParser:
    common = JsonArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--debug", action="store_true", help="在 stderr 显示分步诊断")
    common.add_argument("--json", action="store_true", help="在 stdout 输出 JSON")
    common.add_argument("--profile", help="临时使用指定 ScholarTool profile 名称或路径")
    common.add_argument("--site", type=Path, help="临时使用指定本机配置文件")
    common.add_argument(
        "--campus-provider",
        "--provider",
        dest="campus_provider",
        help="覆盖校园认证 provider",
    )
    common.add_argument("--portal-url", help="手动认证时使用的校园门户 URL")

    root = JsonArgumentParser(
        prog="scholar-fetch",
        description="基于 ScholarTool 沙箱下载 Hugging Face 和 Google Cloud Storage 公开文件。",
        parents=[common],
    )
    root.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = root.add_subparsers(dest="cmd", required=True)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(
            name, parents=[common], help=help_text, description=help_text
        )

    adapter_names = sorted(list_adapters())

    def service_option(command: argparse.ArgumentParser, default: str = "hf") -> None:
        command.add_argument(
            "--service",
            choices=adapter_names,
            default=default,
            help="选择下载通道，默认 hf",
        )

    service_option(add("status", "检查 ScholarTool 下载通道，不登录"))
    doctor = add("doctor", "检查本机依赖、沙箱、配置和通道")
    doctor.add_argument(
        "--service",
        choices=["core", *adapter_names, "auth"],
        default="core",
        help="core 只检查本机依赖；hf/gcs 还检查通道；auth 检查认证 provider",
    )
    auth_parser = add("auth", "检查或执行校园认证")
    auth_parser.add_argument(
        "action",
        choices=["inspect", "login", "status", "setup", "logout"],
        help="认证操作",
    )
    service_option(auth_parser)
    tool = add("tool", "检查 ScholarTool 上游版本或沙箱配置")
    tool.add_argument(
        "action",
        choices=["help", "version", "check", "inspect", "test"],
        help="工具操作",
    )
    service_option(tool)
    add("docs", "列出文档，读取本地说明或在线官方指南").add_argument(
        "page", nargs="?", default="list"
    )
    add("verify", "离线重新计算清单里的大小和 SHA-256").add_argument(
        "manifest", type=Path
    )

    config = add("config", "初始化、查看或校验本机配置")
    config.add_argument("action", choices=["init", "show", "validate"], help="配置操作")
    config.add_argument("--force", action="store_true", help="覆盖已有用户配置")

    campus = add("campus", "管理校园认证 provider")
    campus.add_argument("action", choices=["list", "use", "detect"], help="校园操作")
    campus.add_argument("name", nargs="?", help="provider 名称")
    service_option(campus)

    runtime = add("runtime", "管理可复现 HF Python runtime")
    runtime.add_argument(
        "action", choices=["doctor", "ensure", "repair"], help="runtime 操作"
    )
    runtime.add_argument(
        "--service", choices=["hf"], default="hf", help="选择 runtime，默认 hf"
    )

    for name, spec in list_adapters().items():
        group = add(name, f"{name} 公开数据下载")
        download = group.add_subparsers(dest="action", required=True).add_parser(
            "download",
            parents=[common],
            description=f"通过 {name} adapter 下载公开数据。",
        )
        download.add_argument(
            "--include", action="append", help="可重复，通配符请加引号"
        )
        download.add_argument(
            "--exclude", action="append", help="可重复，通配符请加引号"
        )
        download.add_argument("--max-workers", dest="workers", type=int, default=4)
        download.add_argument("--max-files", type=int, help="允许的最大文件数")
        download.add_argument("--max-bytes", type=int, help="允许的最大总字节数")
        download.add_argument("--timeout", type=int, help="单次 HTTP 超时秒数")
        download.add_argument("--sha256", type=str.lower, help="校验单个文件的外部摘要")
        download.add_argument(
            "--atomic", action="store_true", help="发布失败时回滚本任务文件"
        )
        login = download.add_mutually_exclusive_group()
        login.add_argument(
            "--no-login", action="store_true", help="未认证时直接退出（默认）"
        )
        login.add_argument(
            "--allow-login", action="store_true", help="需要认证时调用配置的 provider"
        )
        spec.configure_parser(download)

    return root


def diagnostics(service: str, config: dict[str, Any]) -> dict[str, Any]:
    import shutil

    tools: dict[str, Path] = {}
    bwrap = config.get("bwrap")
    tools["bwrap"] = Path(bwrap).expanduser() if bwrap else Path("/missing/bwrap")
    if service == "auth":
        provider = get_provider(config.get("campus_provider", "manual"))
        for key in getattr(provider, "required_tools", ()):
            value = config.get(key)
            tools[key] = Path(value).expanduser() if value else Path("/missing/" + key)
    if service not in ("core", "auth"):
        adapter = get_adapter(service)
        if adapter.runtime == "hf":
            from .runtime import ensure_hf_runtime

            prefix = ensure_hf_runtime(config)
            config["hf_prefix"] = str(prefix)
            tools["hf_python"] = prefix / "bin/python3"
        if service == "gcs":
            gcs_adapter.crc32c_function()
    for executable in ("unshare", "nft", "dpkg-deb", "openssl", "curl"):
        tools[executable] = Path(
            shutil.which(executable, path=ENV["PATH"]) or "/missing/" + executable
        )
    if config.get("package_host"):
        tools["ssh"] = Path(shutil.which("ssh", path=ENV["PATH"]) or "/missing/ssh")
    missing = [
        name
        for name, path in tools.items()
        if not path.is_file() or not os.access(path, os.X_OK)
    ]
    if missing:
        raise ConfigError(
            f"依赖不可用 {missing}，请运行 scholar-fetch config show 检查路径"
        )
    result: dict[str, Any] = {
        "packages_via": config.get("package_host") or "direct",
        "tools": {name: str(path) for name, path in tools.items()},
    }
    if "bwrap" in tools:
        result["bwrap"] = sp.check_output(
            [str(tools["bwrap"]), "--version"], env=ENV, text=True
        ).strip()
    if "hf_python" in tools:
        result["huggingface_hub"] = sp.check_output(
            [
                str(tools["hf_python"]),
                "-I",
                "-c",
                "import huggingface_hub; print(huggingface_hub.__version__)",
            ],
            env=ENV,
            text=True,
            stderr=sp.STDOUT,
        ).strip()
    return result


def _profile(
    config: dict[str, Any], reference: str | None
) -> tuple[dict[str, Any], str]:
    name = reference or config["active_profile"]
    return load_profile(name, config), str(name)


def _base_result(
    config: dict[str, Any], profile: dict[str, Any], reference: str, service: str
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "app_version": __version__,
        "profile_version": profile["version"],
        "profile": reference,
        "service": service,
        "provider": config.get("campus_provider", "manual"),
    }


def _use_provider(args: argparse.Namespace, config: dict[str, Any]) -> dict[str, Any]:
    if not args.name:
        raise ConfigError("campus use 需要 provider 名称")
    get_provider(args.name)
    path = (
        Path(args.site).expanduser()
        if args.site
        else Path(config["config_dir"]) / "site.json"
    )
    data = json.loads(path.read_text()) if path.exists() else {}
    data["campus_provider"] = args.name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    temporary.chmod(0o600)
    os.replace(temporary, path)
    return {"provider": args.name, "config": str(path)}


def run(args: argparse.Namespace) -> Any:
    if args.cmd == "docs" and args.page in (
        "list",
        "readme",
        "agent",
        "gcs",
        "debug",
        "upgrade",
        "design",
        "campus",
        "install",
        "providers",
        "provider-plugins",
        "adapter-plugins",
        "credentials",
        "runtime",
        "threat-model",
        "json",
    ):
        return guides.guide(args.page)
    if args.cmd == "verify":
        manifest = args.manifest.expanduser().absolute()
        data = output.verify(manifest)
        return {
            "schema_version": 1,
            "verified": len(data["files"]),
            "manifest": str(manifest),
        }
    if args.cmd == "config" and args.action == "init":
        if args.site:
            config_destination = Path(args.site).expanduser()
        else:
            config_home = Path(
                os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
            )
            config_destination = config_home / "scholar-fetch" / "site.json"
        path = config_init(config_destination, force=args.force)
        return {"schema_version": 1, "config": str(path), "created": True}
    if args.cmd == "campus" and args.action == "list":
        return {
            name: {"name": provider.name, "automatic": name != "manual"}
            for name, provider in list_providers().items()
        }

    config = load_config(args.site)
    if getattr(args, "campus_provider", None):
        config["campus_provider"] = args.campus_provider
    if getattr(args, "portal_url", None):
        config["portal_url"] = args.portal_url
    adapter = get_adapter(args.cmd) if args.cmd in list_adapters() else None
    if adapter is not None and getattr(args, "timeout", None):
        config["http_timeout"] = args.timeout
    validate_config(config)

    if args.cmd == "runtime":
        from .runtime import (
            ensure_hf_runtime,
            hf_runtime_status,
            repair_hf_runtime,
        )

        if args.action == "doctor":
            return hf_runtime_status(config)
        if args.action == "repair":
            return {"runtime": str(repair_hf_runtime(config)), "repaired": True}
        return {"runtime": str(ensure_hf_runtime(config)), "ready": True}
    if args.cmd == "auth" and args.action in ("setup", "logout"):
        if args.action == "setup":
            return auth.setup(config)
        return auth.logout(config)

    if args.cmd == "docs":
        return guides.guide(args.page, config=config)
    if args.cmd == "config":
        if args.action == "validate":
            validate_config(config)
            return {
                "valid": True,
                "config": str(args.site or config["config_dir"] / "site.json"),
            }
        return config
    if args.cmd == "campus":
        if args.action == "use":
            return _use_provider(args, config)
        if args.name:
            get_provider(args.name)
            config["campus_provider"] = args.name
        else:
            get_provider(config["campus_provider"])

    service = adapter.name if adapter is not None else getattr(args, "service", "hf")
    job: dict[str, Any] | None = None
    destination: Path | None = None
    if adapter is not None:
        job = adapter.build_job(args)
        job["atomic"] = bool(getattr(args, "atomic", False))
        adapter.validate_job(job)
        destination = getattr(args, "local_dir", None) or adapter.default_destination(
            job
        )

    profile, profile_reference = _profile(config, args.profile)
    config["profile_reference"] = profile_reference
    if args.cmd == "tool" and args.action == "check":
        item = profile["packages"]["scholartool"]
        actual = package(item, check=True, config=config)
        return {
            "schema_version": 1,
            "profile_version": profile["version"],
            "url": item["url"],
            "pinned": item["sha256"],
            "remote": actual,
            "changed": actual != item["sha256"],
        }

    result = _base_result(config, profile, profile_reference, service)
    if args.cmd == "doctor" and args.service == "core":
        result["diagnostics"] = diagnostics("core", config)
        result["status"] = "ready"
        return result
    if args.cmd == "doctor" and args.service == "auth":
        provider = get_provider(config["campus_provider"])
        result["provider"] = provider.name
        result["diagnostics"] = diagnostics("auth", config)
        if provider.name != "manual":
            result["credentials"] = auth.credentials.credential_backend_status(config)
        result["status"] = "ready"
        return result

    if destination is not None and job is not None and not job["dry_run"]:
        output.preflight_destination(destination)

    with tempfile.TemporaryDirectory(prefix="scholar-fetch-", dir="/tmp") as temporary:
        channel = Channel(Path(temporary), profile, config, args.debug, service)
        if args.cmd == "tool" and args.action in ("help", "version", "test"):
            return sanitized(channel.run(args.action)).strip()
        if args.cmd == "doctor":
            result["diagnostics"] = diagnostics(service, config)
            result["sandbox"] = channel.run("test").strip()
        channel.activate()
        if args.cmd == "tool":
            if channel.selected is None:
                raise RuntimeError("通道尚未激活")
            return dict(
                **result,
                targets=channel.selected["targets"],
                ca_der_sha256=profile["ca_der_sha256"],
            )
        if args.cmd in ("status", "doctor", "campus"):
            state = auth.status(
                channel,
                config,
                debug=args.debug,
                portal_url=config.get("portal_url"),
                timeout=config.get("campus", {}).get("timeout"),
            )
            return {**result, **state}
        if args.cmd == "auth":
            if args.action == "status":
                return {
                    **result,
                    **auth.status(
                        channel,
                        config,
                        debug=args.debug,
                        portal_url=config.get("portal_url"),
                    ),
                }
            if args.action == "inspect":
                return {
                    **result,
                    **auth.inspect(
                        channel,
                        config,
                        debug=args.debug,
                        portal_url=config.get("portal_url"),
                    ),
                }
            auth_state = auth.authorize(
                channel,
                config,
                allow=True,
                debug=args.debug,
                portal_url=config.get("portal_url"),
                timeout=config.get("campus", {}).get("timeout"),
            )
            return dict(**result, status=auth_state)

        auth.authorize(
            channel,
            config,
            allow=bool(getattr(args, "allow_login", False)),
            debug=args.debug,
            portal_url=config.get("portal_url"),
            timeout=config.get("campus", {}).get("timeout"),
        )
        if job is not None and destination is not None:
            return output.transfer(channel, job, destination)
    raise RuntimeError("未处理的操作")


def _error_code(exc: Exception) -> str:
    if isinstance(exc, ConfigError):
        return "config_error"
    if isinstance(exc, AuthenticationRequired):
        return "auth_required"
    if isinstance(exc, AuthStateError):
        return "auth_state"
    if isinstance(exc, ChecksumMismatch):
        return "checksum_mismatch"
    if isinstance(exc, OutputConflict):
        return "output_conflict"
    if isinstance(exc, ScholarFetchError):
        return "scholar_fetch_error"
    return "runtime_error"


def main() -> int:
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    args = parser().parse_args(
        namespace=argparse.Namespace(
            debug=False,
            json=False,
            profile=None,
            site=None,
            campus_provider=None,
            portal_url=None,
        )
    )
    try:
        data = run(args)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, default=str))
        elif isinstance(data, str):
            print(data)
        elif args.cmd in list_adapters():
            adapter = get_adapter(args.cmd)
            label = adapter.describe(data, data)
            print(
                label,
                "预检"
                if data["dry_run"]
                else "已校验本地文件"
                if data.get("reused")
                else "下载完成",
            )
            for item in data["files"]:
                print(
                    item["size"],
                    item["path"],
                    "generation=" + item["generation"] if "generation" in item else "",
                    item.get("sha256", item.get("crc32c", "")),
                )
            if data.get("transfer_seconds"):
                print(
                    "传输 {:.2f} 秒，平均 {:.2f} MB/s".format(
                        data["transfer_seconds"],
                        data["download_bytes"] / data["transfer_seconds"] / 1e6,
                    )
                )
            if all(item["size"] is not None for item in data["files"]):
                print(
                    len(data["files"]),
                    "个文件，共",
                    sum(item["size"] for item in data["files"]),
                    "字节",
                )
            if data.get("manifest"):
                print("清单", data["manifest"])
        else:
            for key, value in data.items():
                print(
                    key,
                    json.dumps(value, ensure_ascii=False, default=str)
                    if isinstance(value, (dict, list))
                    else value,
                )
        if args.cmd in ("doctor", "status") and data.get("status") not in (
            "ready",
            None,
        ):
            return 3
        return 0
    except (
        ScholarFetchError,
        ValueError,
        KeyError,
        RuntimeError,
        OSError,
        sp.SubprocessError,
    ) as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "error": type(exc).__name__,
                        "code": _error_code(exc),
                        "detail": str(exc),
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"{type(exc).__name__}  {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("下载已中止，原命令可以重试", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
