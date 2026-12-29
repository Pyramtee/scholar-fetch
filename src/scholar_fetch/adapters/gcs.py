"""Google Cloud Storage adapter specification."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .. import gcs_adapter, output
from .base import (
    DEFAULT_CONNECTIONS,
    DEFAULT_MIN_SPLIT_SIZE,
    DEFAULT_RANGE_RETRIES,
    AdapterSpec,
)


class GCSAdapterSpec(AdapterSpec):
    """CLI and job construction for public Google Cloud Storage objects."""

    def __init__(self) -> None:
        super().__init__(
            name="gcs",
            module="scholar_fetch.gcs_adapter",
            default_host="www.googleapis.com",
            runtime="python",
            endpoint_key="gcs_endpoint",
            allowed_endpoints=("www.googleapis.com", "storage.googleapis.com"),
            info_actions=("ls", "stat"),
        )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "uri",
            help="gs://bucket/object 或无签名的 https://storage.googleapis.com/bucket/object",
        )
        parser.add_argument(
            "-r",
            "--recursive",
            action="store_true",
            help="下载以 / 结尾的前缀，支持 --include 和 --exclude",
        )
        parser.add_argument("--generation", help="固定单个 GCS 对象的版本号")
        parser.add_argument(
            "--local-dir",
            type=Path,
            help="默认 ./<bucket>，单文件保存为原文件名，目录保留前缀以下的结构",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="仅列出对象、版本、大小和 CRC32C"
        )

    def build_job(self, args: argparse.Namespace) -> dict[str, Any]:
        recursive = bool(getattr(args, "recursive", False))
        bucket, key = gcs_adapter.parse_uri(args.uri, recursive)
        return {
            "source": "gcs",
            "bucket": bucket,
            "object": key,
            "recursive": recursive,
            "generation": getattr(args, "generation", None),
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
        return Path(job["bucket"])

    def validate_job(self, job: dict[str, Any]) -> None:
        output.validate_job(job)

    def configure_info_parser(
        self, parser: argparse.ArgumentParser, action: str | None = None
    ) -> None:
        parser.add_argument(
            "uri", help="gs://bucket/object 或 storage.googleapis.com 地址"
        )
        if action == "ls":
            parser.add_argument(
                "-r", "--recursive", action="store_true", help="列举前缀"
            )
            parser.add_argument("--include", action="append", help="可重复通配符")
            parser.add_argument("--exclude", action="append", help="可重复通配符")
        else:
            parser.add_argument("--generation", help="固定对象版本")

    def build_info_job(
        self, args: argparse.Namespace, action: str | None = None
    ) -> dict[str, Any]:
        recursive = bool(getattr(args, "recursive", False)) if action == "ls" else False
        bucket, key = gcs_adapter.parse_uri(args.uri, recursive)
        return {
            "source": "gcs",
            "bucket": bucket,
            "object": key,
            "recursive": recursive,
            "generation": getattr(args, "generation", None),
            "include": getattr(args, "include", None),
            "exclude": getattr(args, "exclude", None),
            "workers": 1,
            "connections": DEFAULT_CONNECTIONS,
            "min_split_size": DEFAULT_MIN_SPLIT_SIZE,
            "range_retries": DEFAULT_RANGE_RETRIES,
            "dry_run": True,
            "sha256": None,
            "max_files": None,
            "max_bytes": None,
        }

    def describe(self, job: dict[str, Any], result: dict[str, Any]) -> str:
        return f"gs://{job['bucket']}/{job['object']}"


GCS_SPEC = GCSAdapterSpec()
