"""Interface for download adapters used by the CLI and sandbox."""

from __future__ import annotations

import argparse
import importlib.util
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..errors import ConfigError

Runtime = Literal["hf", "python"]


@dataclass
class AdapterSpec(ABC):
    """Describe a source-specific command and its sandbox runtime module.

    ``module`` names the module executed inside the download sandbox.  It must
    provide ``fetch(job, dest=None)``; ``module_file`` resolves that module on
    the host so the sandbox launcher can mount it.
    """

    name: str
    module: str
    default_host: str
    runtime: Runtime
    endpoint_key: str | None = None
    allowed_endpoints: tuple[str, ...] = ()
    version: str | None = None
    info_actions: tuple[str, ...] = ()

    @abstractmethod
    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        """Add source-specific arguments to a download subparser."""

    @abstractmethod
    def build_job(self, args: argparse.Namespace) -> dict[str, Any]:
        """Build a JSON-serializable sandbox job from parsed arguments."""

    @abstractmethod
    def default_destination(self, job: dict[str, Any]) -> Path:
        """Return the destination used when ``--local-dir`` is omitted."""

    @abstractmethod
    def validate_job(self, job: dict[str, Any]) -> None:
        """Validate a job before it is sent to the sandbox."""

    @abstractmethod
    def describe(self, job: dict[str, Any], result: dict[str, Any]) -> str:
        """Return the human-readable download label."""

    def configure_info_parser(
        self, parser: argparse.ArgumentParser, action: str | None = None
    ) -> None:
        """Configure an optional metadata query subcommand."""

        raise ConfigError(f"{self.name} adapter 不支持信息查询")

    def build_info_job(
        self, args: argparse.Namespace, action: str | None = None
    ) -> dict[str, Any]:
        """Build a metadata-only job for an information query."""

        raise ConfigError(f"{self.name} adapter 不支持信息查询")

    def module_file(self) -> Path:
        """Resolve and return the runtime module file for sandbox mounting."""

        try:
            spec = importlib.util.find_spec(self.module)
        except Exception as exc:
            raise ConfigError(f"无法定位 adapter 模块 {self.module!r}: {exc}") from exc
        if spec is None or not spec.origin:
            raise ConfigError(f"adapter 模块没有可执行文件: {self.module}")
        path = Path(spec.origin).resolve()
        if not path.is_file():
            raise ConfigError(f"adapter 模块文件不存在: {path}")
        return path

    def module_mount(self) -> tuple[Path, str]:
        """Return the top-level import path to mount and its module name."""

        top_level = self.module.split(".", 1)[0]
        try:
            spec = importlib.util.find_spec(top_level)
        except Exception as exc:
            raise ConfigError(f"无法定位 adapter 包 {top_level!r}: {exc}") from exc
        if spec is None:
            raise ConfigError(f"adapter 包不存在: {top_level}")
        if spec.submodule_search_locations:
            candidates = [
                Path(item).resolve() for item in spec.submodule_search_locations
            ]
            path = next((item for item in candidates if item.is_dir()), None)
            if path is None:
                raise ConfigError(f"adapter 包目录不存在: {top_level}")
            return path, top_level
        if not spec.origin:
            raise ConfigError(f"adapter 模块没有可执行文件: {top_level}")
        path = Path(spec.origin).resolve()
        if not path.is_file():
            raise ConfigError(f"adapter 模块文件不存在: {path}")
        return path, top_level
