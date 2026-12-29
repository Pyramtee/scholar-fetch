"""Command-line interface for scholar-fetch."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import resource
import signal
import subprocess as sp
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from . import auth, gcs_adapter, guides, output
from .adapters import get_adapter, list_adapters
from .adapters.base import add_range_options
from .campus import get_provider, list_providers
from .channel import Channel, sanitized
from .config import (
    config_init,
    load_config,
    load_profile,
    resolve_config_path,
    validate_config,
)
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
    output_mode = common.add_mutually_exclusive_group()
    output_mode.add_argument(
        "--quiet", action="store_true", help="关闭进度和非必要输出"
    )
    output_mode.add_argument(
        "--verbose", action="store_true", help="显示详细进度和诊断"
    )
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
    doctor_mode = doctor.add_mutually_exclusive_group()
    doctor_mode.add_argument(
        "--service",
        choices=["core", *adapter_names, "auth", "all"],
        default="core",
        help="core 只检查本机依赖；hf/gcs 还检查通道；auth 检查认证 provider",
    )
    doctor_mode.add_argument(
        "--all", action="store_true", help="检查 core、所有 adapter 和认证 provider"
    )
    auth_parser = add("auth", "检查或执行校园认证")
    auth_parser.add_argument(
        "action",
        choices=["inspect", "login", "status", "setup", "logout"],
        help="认证操作",
    )
    auth_parser.add_argument(
        "--backend",
        choices=["auto", "keyring", "secret-tool", "file", "none"],
        help="凭据后端",
    )
    auth_parser.add_argument("--check", action="store_true", help="只检查凭据后端")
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
    campus_login = campus.add_mutually_exclusive_group()
    campus_login.add_argument(
        "--no-login", action="store_true", help="未认证时直接退出（默认）"
    )
    campus_login.add_argument(
        "--allow-login", action="store_true", help="需要认证时调用配置的 provider"
    )
    service_option(campus)

    runtime = add("runtime", "管理可复现 HF Python runtime")
    runtime.add_argument(
        "action", choices=["doctor", "ensure", "repair"], help="runtime 操作"
    )
    runtime.add_argument(
        "--service", choices=["hf"], default="hf", help="选择 runtime，默认 hf"
    )

    quickstart = add("quickstart", "交互式检查安装、配置、runtime 和通道")
    quickstart.add_argument(
        "--non-interactive", action="store_true", help="不询问，只输出检查计划"
    )

    setup = add("setup", "显示或执行环境准备步骤")
    setup_mode = setup.add_mutually_exclusive_group()
    setup_mode.add_argument("--dry-run", action="store_true", help="只打印依赖安装计划")
    setup_mode.add_argument(
        "--apply", action="store_true", help="执行无需 sudo 的准备步骤"
    )

    add("completion", "生成 shell 补全脚本").add_argument(
        "shell", choices=["bash", "zsh", "fish"], help="shell 类型"
    )

    cache = add("cache", "管理包、runtime 和任务缓存")
    cache.add_argument("action", choices=["info", "prune"], help="缓存操作")
    cache.add_argument("--apply", action="store_true", help="实际删除；默认 dry-run")
    cache.add_argument("--older-than-days", type=int, help="仅清理超过天数的缓存")

    jobs = add("jobs", "查看和清理输出目录中的下载任务")
    jobs.add_argument("action", choices=["list", "clean"], help="任务操作")
    jobs.add_argument("--root", type=Path, default=Path("."), help="输出目录")
    jobs.add_argument("--apply", action="store_true", help="实际清理；默认 dry-run")

    apply = add("apply", "按 plan 文件执行下载")
    apply.add_argument("plan", type=Path)
    apply_login = apply.add_mutually_exclusive_group()
    apply_login.add_argument(
        "--no-login", action="store_true", help="未认证时直接退出（默认）"
    )
    apply_login.add_argument(
        "--allow-login", action="store_true", help="需要认证时调用配置的 provider"
    )
    batch = add("batch", "批量执行任务文件")
    batch.add_argument("job_file", type=Path)
    batch_mode = batch.add_mutually_exclusive_group()
    batch_mode.add_argument(
        "--dry-run", action="store_true", help="预检并显示任务（默认）"
    )
    batch_mode.add_argument(
        "--validate",
        action="store_true",
        help="离线校验任务参数和目标目录，不创建通道或登录",
    )
    batch_mode.add_argument("--apply", action="store_true", help="实际执行")

    def download_options(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--include", action="append", help="可重复，通配符请加引号"
        )
        command.add_argument(
            "--exclude", action="append", help="可重复，通配符请加引号"
        )
        command.add_argument("--max-workers", dest="workers", type=int, default=4)
        add_range_options(command)
        command.add_argument("--max-files", type=int, help="允许的最大文件数")
        command.add_argument("--max-bytes", type=int, help="允许的最大总字节数")
        command.add_argument("--timeout", type=int, help="单次 HTTP 超时秒数")
        command.add_argument("--sha256", type=str.lower, help="校验单个文件的外部摘要")
        command.add_argument(
            "--atomic", action="store_true", help="发布失败时回滚本任务文件"
        )
        login = command.add_mutually_exclusive_group()
        login.add_argument(
            "--no-login", action="store_true", help="未认证时直接退出（默认）"
        )
        login.add_argument(
            "--allow-login", action="store_true", help="需要认证时调用配置的 provider"
        )

    for name, spec in list_adapters().items():
        group = add(name, f"{name} 公开数据下载")
        actions = group.add_subparsers(dest="action", required=True)
        download = actions.add_parser(
            "download",
            parents=[common],
            description=f"通过 {name} adapter 下载公开数据。",
        )
        download_options(download)
        spec.configure_parser(download)

        plan = actions.add_parser(
            "plan",
            parents=[common],
            description=f"生成 {name} 下载计划，不写入目标目录。",
        )
        download_options(plan)
        spec.configure_parser(plan)
        plan.add_argument(
            "--output", type=Path, required=True, help="plan JSON 输出路径"
        )

        for info_action in spec.info_actions:
            info = actions.add_parser(
                info_action,
                parents=[common],
                description=f"查询 {name} 元数据。",
            )
            info_login = info.add_mutually_exclusive_group()
            info_login.add_argument(
                "--no-login", action="store_true", help="未认证时直接退出（默认）"
            )
            info_login.add_argument(
                "--allow-login",
                action="store_true",
                help="需要认证时调用配置的 provider",
            )
            spec.configure_info_parser(info, info_action)

    return root


def diagnostics(service: str, config: dict[str, Any]) -> dict[str, Any]:
    import shutil

    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError as exc:
        raise ConfigError("缺少 libseccomp2，请安装系统依赖后重试") from exc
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


def _auth_check(config: dict[str, Any]) -> dict[str, Any]:
    provider = get_provider(config["campus_provider"])
    result: dict[str, Any] = {
        "provider": provider.name,
        "diagnostics": diagnostics("auth", config),
        "status": "ready",
    }
    if getattr(provider, "requires_credentials", False):
        backend = auth.credentials.credential_backend_status(config)
        result["credentials"] = backend
        if not backend.get("available"):
            result["status"] = "failed"
            result["error"] = backend.get("detail", "凭据后端不可用")
    return result


def _doctor_service(
    config: dict[str, Any],
    profile: dict[str, Any],
    service: str,
    debug: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {"diagnostics": diagnostics(service, config)}
    with tempfile.TemporaryDirectory(
        prefix="scholar-fetch-doctor-", dir="/tmp"
    ) as temporary:
        channel = Channel(Path(temporary), profile, config, debug, service)
        result["sandbox"] = channel.run("test").strip()
        channel.activate()
        result.update(
            auth.status(
                channel,
                config,
                debug=debug,
                portal_url=config.get("portal_url"),
                timeout=config.get("campus", {}).get("timeout"),
            )
        )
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


def _execute_job(
    adapter_name: str,
    job: dict[str, Any],
    destination: Path,
    config: dict[str, Any],
    profile: dict[str, Any],
    debug: bool = False,
    allow_login: bool = False,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="scholar-fetch-", dir="/tmp") as temporary:
        channel = Channel(Path(temporary), profile, config, debug, adapter_name)
        channel.activate()
        auth.authorize(
            channel,
            config,
            allow=allow_login,
            debug=debug,
            portal_url=config.get("portal_url"),
            timeout=config.get("campus", {}).get("timeout"),
        )
        return output.transfer(channel, job, destination)


def _use_provider(args: argparse.Namespace, config: dict[str, Any]) -> dict[str, Any]:
    if not args.name:
        raise ConfigError("campus use 需要 provider 名称")
    get_provider(args.name)
    path = resolve_config_path(args.site)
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
        "readme-zh",
        "agent",
        "gcs",
        "debug",
        "upgrade",
        "design",
        "campus",
        "install",
        "install-en",
        "campus-en",
        "quickstart-en",
        "quickstart-zh",
        "supported-sources",
        "multi-connection",
        "multi-connection-zh",
        "state",
        "state-zh",
        "plans",
        "plans-zh",
        "releasing",
        "sandbox-ci",
        "testing",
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
        path = config_init(resolve_config_path(args.site), force=args.force)
        return {"schema_version": 1, "config": str(path), "created": True}
    if args.cmd == "campus" and args.action == "list":
        return {
            name: {"name": provider.name, "automatic": name != "manual"}
            for name, provider in list_providers().items()
        }
    if args.cmd == "completion":
        from .completion import generate

        return {"shell": args.shell, "script": generate(args.shell)}
    if args.cmd == "batch" and getattr(args, "validate", False):
        from .batch import load_jobs, validate_batch

        return validate_batch(load_jobs(args.job_file))

    config = load_config(args.site, allow_missing=args.cmd in ("quickstart", "setup"))
    if args.site:
        config["_site_path"] = str(Path(args.site).expanduser())
    if getattr(args, "campus_provider", None):
        config["campus_provider"] = args.campus_provider
    if getattr(args, "portal_url", None):
        config["portal_url"] = args.portal_url
    config["quiet"] = bool(
        getattr(args, "quiet", False) or getattr(args, "json", False)
    )
    config["verbose"] = bool(getattr(args, "verbose", False))
    if config["verbose"]:
        args.debug = True
    adapter = get_adapter(args.cmd) if args.cmd in list_adapters() else None
    if adapter is not None and getattr(args, "timeout", None):
        config["http_timeout"] = args.timeout
    validate_config(config)

    if args.cmd == "quickstart":
        from .quickstart import run as quickstart_run

        return quickstart_run(
            config, interactive=not args.non_interactive and not args.json
        )
    if args.cmd == "setup":
        from .quickstart import dependency_plan

        setup_plan = dependency_plan(config)
        if not args.apply:
            return {"schema_version": 1, "dry_run": True, "steps": setup_plan}
        if setup_plan:
            raise ConfigError(
                "缺少系统依赖；请先按 setup --dry-run 的命令手动安装，再重试 setup --apply"
            )
        site_path = resolve_config_path(args.site)
        created = not site_path.exists()
        if created:
            config_init(site_path)
            config = load_config(site_path)
        from .runtime import ensure_hf_runtime

        prefix = ensure_hf_runtime(config)
        return {
            "schema_version": 1,
            "dry_run": False,
            "config": str(site_path),
            "config_created": created,
            "runtime": str(prefix),
            "steps": [],
        }
    if args.cmd == "cache":
        from . import state as state_manager

        if args.action == "info":
            return state_manager.cache_info(config)
        return state_manager.cache_prune(
            config,
            dry_run=not args.apply,
            older_than_days=args.older_than_days,
        )
    if args.cmd == "jobs":
        from . import state as state_manager

        if args.action == "list":
            return {"jobs": state_manager.jobs_list(args.root)}
        return state_manager.jobs_clean(args.root, dry_run=not args.apply)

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
            provider = get_provider(config["campus_provider"])
            if args.check:
                if not getattr(provider, "requires_credentials", False):
                    return auth.setup(config, backend=args.backend)
                return auth.credentials.credential_backend_status(
                    config, backend=args.backend
                )
            if args.json and getattr(provider, "requires_credentials", False):
                raise ConfigError(
                    "JSON 模式不支持交互式凭据输入；请运行 auth setup（不带 --json）"
                )
            return auth.setup(config, backend=args.backend)
        return auth.logout(config, backend=args.backend)
    if args.cmd == "auth" and args.backend:
        config["_credential_backend"] = args.backend

    if args.cmd == "docs":
        return guides.guide(args.page, config=config)
    if args.cmd == "config":
        if args.action == "validate":
            validate_config(config)
            return {
                "valid": True,
                "config": str(resolve_config_path(args.site)),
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

    if args.cmd == "doctor" and getattr(args, "all", False):
        args.service = "all"
    service = adapter.name if adapter is not None else getattr(args, "service", "hf")
    job: dict[str, Any] | None = None
    destination: Path | None = None
    if adapter is not None:
        if args.action in adapter.info_actions:
            job = adapter.build_info_job(args, args.action)
        else:
            job = adapter.build_job(args)
            if args.action == "plan":
                job["dry_run"] = True
        job["atomic"] = (
            bool(getattr(args, "atomic", False)) and args.action == "download"
        )
        job["quiet"] = config["quiet"]
        job["verbose"] = config["verbose"]
        job["progress_tty"] = sys.stderr.isatty() and not config["quiet"]
        adapter.validate_job(job)
        if args.action not in adapter.info_actions:
            destination = getattr(
                args, "local_dir", None
            ) or adapter.default_destination(job)

    profile, profile_reference = _profile(config, args.profile)
    config["profile_reference"] = profile_reference
    if args.cmd == "batch":
        from .batch import _parse_adapter_args, load_jobs, run_batch

        def run_batch_job(
            item: dict[str, Any], dry_run: bool = False
        ) -> dict[str, Any]:
            item_adapter = get_adapter(item["adapter"])
            namespace = _parse_adapter_args(item_adapter, item["args"])
            item_job = item_adapter.build_job(namespace)
            item_job["dry_run"] = bool(dry_run or item_job.get("dry_run", False))
            item_job["quiet"] = config["quiet"]
            item_job["verbose"] = config["verbose"]
            item_job["progress_tty"] = sys.stderr.isatty() and not config["quiet"]
            item_job["atomic"] = bool(item["args"].get("atomic", False))
            item_adapter.validate_job(item_job)
            return _execute_job(
                item_adapter.name,
                item_job,
                Path(item["dest"]),
                config,
                profile,
                debug=args.debug,
                allow_login=bool(
                    not item_job["dry_run"] and item["args"].get("allow_login", False)
                ),
            )

        return run_batch(
            load_jobs(args.job_file), run_batch_job, dry_run=not args.apply
        )
    if args.cmd == "apply":
        from .plan import apply_plan, load_plan

        plan = load_plan(args.plan)
        plan_job = plan["job"]
        plan_job["quiet"] = config["quiet"]
        plan_job["verbose"] = config["verbose"]
        plan_job["progress_tty"] = sys.stderr.isatty() and not config["quiet"]
        allow_login = bool(getattr(args, "allow_login", False))
        with tempfile.TemporaryDirectory(
            prefix="scholar-fetch-", dir="/tmp"
        ) as temporary:

            def plan_channel(adapter_name: str, _config: dict[str, Any]) -> Channel:
                channel = Channel(
                    Path(temporary), profile, config, args.debug, adapter_name
                )
                channel.activate()
                auth.authorize(
                    channel,
                    config,
                    allow=allow_login,
                    debug=args.debug,
                    portal_url=config.get("portal_url"),
                    timeout=config.get("campus", {}).get("timeout"),
                )
                return channel

            return apply_plan(plan, plan_channel, config)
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
    if args.cmd == "doctor" and args.service == "all":
        checks: dict[str, Any] = {}
        for check_service in ("core", *sorted(list_adapters()), "auth"):
            try:
                if check_service == "core":
                    checks[check_service] = {
                        "status": "ready",
                        "diagnostics": diagnostics(check_service, config),
                    }
                elif check_service == "auth":
                    checks[check_service] = _auth_check(config)
                else:
                    checks[check_service] = _doctor_service(
                        config, profile, check_service, args.debug
                    )
            except Exception as exc:
                checks[check_service] = {
                    "status": "failed",
                    "error": str(exc),
                }
        result["checks"] = checks
        result["status"] = (
            "ready"
            if all(item["status"] == "ready" for item in checks.values())
            else "failed"
        )
        return result
    if args.cmd == "doctor" and args.service == "core":
        result["diagnostics"] = diagnostics("core", config)
        result["status"] = "ready"
        return result
    if args.cmd == "doctor" and args.service == "auth":
        return {**result, **_auth_check(config)}
    if args.cmd == "doctor":
        return {**result, **_doctor_service(config, profile, service, args.debug)}

    if adapter is not None and args.action in adapter.info_actions:
        assert job is not None
        preview = _execute_job(
            adapter.name,
            job,
            Path("."),
            config,
            profile,
            debug=args.debug,
            allow_login=bool(getattr(args, "allow_login", False)),
        )
        return {**result, **preview}
    if adapter is not None and args.action == "plan":
        from .plan import save_plan

        assert job is not None
        preview = _execute_job(
            adapter.name,
            job,
            destination or Path("."),
            config,
            profile,
            debug=args.debug,
            allow_login=bool(getattr(args, "allow_login", False)),
        )
        job["local_dir"] = str(Path(os.path.abspath(destination or Path("."))))
        path = save_plan(adapter.name, job, preview, args.output)
        plan_result = {**result, "plan": str(path), "files": len(preview["files"])}
        if "range_plans" in preview:
            plan_result["range_plans"] = preview["range_plans"]
        return plan_result

    if destination is not None and job is not None and not job["dry_run"]:
        output.preflight_destination(destination)

    with tempfile.TemporaryDirectory(prefix="scholar-fetch-", dir="/tmp") as temporary:
        channel = Channel(Path(temporary), profile, config, args.debug, service)
        if args.cmd == "tool" and args.action in ("help", "version", "test"):
            return sanitized(channel.run(args.action)).strip()
        channel.activate()
        if args.cmd == "tool":
            if channel.selected is None:
                raise RuntimeError("通道尚未激活")
            return dict(
                **result,
                targets=channel.selected["targets"],
                ca_der_sha256=profile["ca_der_sha256"],
            )
        if args.cmd == "campus" and args.action == "detect":
            from .campus.detect import detect_portal

            if getattr(args, "allow_login", False):
                auth.authorize(
                    channel,
                    config,
                    allow=True,
                    debug=args.debug,
                    portal_url=config.get("portal_url"),
                    timeout=config.get("campus", {}).get("timeout"),
                )
            return {**result, **detect_portal(channel, config)}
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


def _human_bytes(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"


def _print_range_plans(data: dict[str, Any]) -> None:
    for plan in data.get("range_plans", []):
        connections = plan.get("connections", plan.get("range_count", 1))
        print(
            "Range 计划",
            plan["path"],
            "连接",
            connections,
            "范围",
            plan.get("range_count", len(plan.get("ranges", []))),
        )
        for byte_range in plan.get("ranges", []):
            print(" ", byte_range["start"], "-", byte_range["end"])


def _print_download(adapter: Any, data: dict[str, Any], quiet: bool = False) -> None:
    if quiet:
        return
    print(
        adapter.describe(data, data),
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
    _print_range_plans(data)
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


def _print_text_result(args: argparse.Namespace, data: dict[str, Any]) -> None:
    if args.cmd in list_adapters():
        _print_download(get_adapter(args.cmd), data, quiet=args.quiet)
    elif args.cmd == "apply":
        _print_download(get_adapter(data["source"]), data, quiet=args.quiet)
    elif args.cmd == "quickstart":
        print("Quickstart:", data["status"])
        for step in data["steps"]:
            print(f"  {step['step']}: {step['status']} ({step['command']})")
            if step.get("next_command"):
                print("    next:", step["next_command"])
    elif args.cmd == "setup":
        if not data["dry_run"]:
            print("Configuration:", data["config"])
            print("HF runtime:", data["runtime"])
            return
        if not data["steps"]:
            print("Required host dependencies are ready.")
        for step in data["steps"]:
            print(step["command"], "->", ", ".join(step["tools"]))
    elif args.cmd == "cache":
        if args.action == "info":
            print("Cache:", data["package_cache"]["path"])
            print("  packages:", _human_bytes(data["package_cache"]["bytes"]))
            print("  HF runtime:", _human_bytes(data["hf_runtime"]["bytes"]))
            for item in data["outputs"]:
                print("  output:", item["path"], _human_bytes(item["bytes"]))
            print("  total:", _human_bytes(data["total_bytes"]))
        else:
            paths = data["removed"] if not data["dry_run"] else data["would_remove"]
            print("Cache prune:", "applied" if not data["dry_run"] else "dry-run")
            for item in paths:
                print(" ", item["path"])
            print("Files:", data["files"], "bytes:", data["bytes"])
    elif args.cmd == "jobs":
        if args.action == "list":
            if not data["jobs"]:
                print("No download jobs found.")
            for job in data["jobs"]:
                print(
                    job["task"],
                    job["source"],
                    job["file_count"],
                    "files",
                    _human_bytes(job["total_bytes"]),
                    job["manifest_path"],
                )
        else:
            paths = data["removed"] if not data["dry_run"] else data["would_remove"]
            print("Job cleanup:", "applied" if not data["dry_run"] else "dry-run")
            for item in paths:
                print(" ", item["path"])
    elif args.cmd == "batch":
        if data.get("validated"):
            print("Batch: validated (offline)")
            for job in data["jobs"]:
                print(" ", job["name"], job["adapter"], job["dest"], job["status"])
        else:
            print("Batch:", data["status"], "(dry-run)" if data["dry_run"] else "")
            for job in data["jobs"]:
                print(" ", job["name"], job["status"], job.get("error", ""))
                result = job.get("result")
                if isinstance(result, dict):
                    _print_range_plans(result)
    else:
        for key, value in data.items():
            # run() returns explicitly requested local results, never credential values.
            rendered = (
                json.dumps(value, ensure_ascii=False, default=str)
                if isinstance(value, (dict, list))
                else value
            )
            print(key, rendered)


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
            quiet=False,
            verbose=False,
        )
    )
    try:
        if args.json:
            # Keep stdout machine-readable even if a provider or plugin logs.
            with redirect_stdout(sys.stderr):
                data = run(args)
        else:
            data = run(args)
        if args.json:
            # JSON output is the explicit CLI result; credential values are never returned.
            payload = json.dumps(data, ensure_ascii=False, default=str)
            print(payload)
        elif args.cmd == "completion":
            print(data["script"], end="" if data["script"].endswith("\n") else "\n")
        elif isinstance(data, str):
            # String results are local documentation or tool output, not credentials.
            print(data)
        elif args.cmd in list_adapters() and args.action == "plan":
            print("计划", data["plan"], "文件", data["files"])
            _print_range_plans(data)
        else:
            _print_text_result(args, data)
        if (
            args.cmd in ("doctor", "status")
            and data.get("status") not in ("ready", None)
        ) or (
            args.cmd == "campus"
            and args.action == "detect"
            and data.get("auth_required") is True
        ):
            return 3
        if args.cmd == "batch" and data.get("status") != "success":
            return 1
        if args.cmd == "quickstart" and data.get("status") != "ready":
            return 3
        if (
            args.cmd == "auth"
            and args.action == "setup"
            and args.check
            and data.get("available") is False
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
        return 3 if isinstance(exc, AuthenticationRequired) else 1
    except KeyboardInterrupt:
        print("下载已中止，原命令可以重试", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
