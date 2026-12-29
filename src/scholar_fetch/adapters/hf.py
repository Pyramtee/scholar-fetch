"""Hugging Face adapter specification."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .. import output
from .base import (
    DEFAULT_CONNECTIONS,
    DEFAULT_MIN_SPLIT_SIZE,
    DEFAULT_RANGE_RETRIES,
    AdapterSpec,
)


class HFAdapterSpec(AdapterSpec):
    """CLI and job construction for public Hugging Face repositories."""

    def __init__(self) -> None:
        super().__init__(
            name="hf",
            module="scholar_fetch.hf_adapter",
            default_host="huggingface.co",
            runtime="hf",
            info_actions=("info",),
        )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("repo", help="例如 ylecun/mnist")
        parser.add_argument(
            "files", nargs="*", help="文件名或以 / 结尾的子目录，省略即整仓"
        )
        parser.add_argument(
            "--repo-type",
            "--type",
            choices=["model", "dataset", "space"],
            default="model",
        )
        parser.add_argument("--revision", help="分支、标签或提交号")
        parser.add_argument(
            "--dry-run", action="store_true", help="仅列出文件大小和提交号"
        )
        parser.add_argument(
            "--local-dir", type=Path, help="默认为当前目录下仓库同名目录"
        )

    def build_job(self, args: argparse.Namespace) -> dict[str, Any]:
        return {
            "source": "hf",
            "repo": args.repo,
            "repo_type": getattr(args, "repo_type", "model"),
            "files": list(getattr(args, "files", None) or ()),
            "revision": getattr(args, "revision", None),
            "include": getattr(args, "include", None),
            "exclude": getattr(args, "exclude", None),
            "workers": getattr(args, "workers", 4),
            "connections": getattr(args, "connections", DEFAULT_CONNECTIONS),
            "min_split_size": getattr(args, "min_split_size", DEFAULT_MIN_SPLIT_SIZE),
            "range_retries": getattr(args, "range_retries", DEFAULT_RANGE_RETRIES),
            "dry_run": getattr(args, "dry_run", False),
            "sha256": getattr(args, "sha256", None),
            "max_files": getattr(args, "max_files", None),
            "max_bytes": getattr(args, "max_bytes", None),
        }

    def default_destination(self, job: dict[str, Any]) -> Path:
        return Path(job["repo"].split("/")[-1])

    def validate_job(self, job: dict[str, Any]) -> None:
        output.validate_job(job)

    def configure_info_parser(
        self, parser: argparse.ArgumentParser, action: str | None = None
    ) -> None:
        parser.add_argument("repo", help="例如 ylecun/mnist")
        parser.add_argument(
            "--repo-type",
            "--type",
            choices=["model", "dataset", "space"],
            default="model",
        )
        parser.add_argument("--revision", help="分支、标签或提交号")

    def build_info_job(
        self, args: argparse.Namespace, action: str | None = None
    ) -> dict[str, Any]:
        return {
            "source": "hf",
            "repo": args.repo,
            "repo_type": getattr(args, "repo_type", "model"),
            "files": [],
            "revision": getattr(args, "revision", None),
            "include": None,
            "exclude": None,
            "workers": 1,
            "dry_run": True,
            "sha256": None,
            "max_files": None,
            "max_bytes": None,
        }

    def describe(self, job: dict[str, Any], result: dict[str, Any]) -> str:
        return f"{job['repo']} {result['commit']}"


HF_SPEC = HFAdapterSpec()
