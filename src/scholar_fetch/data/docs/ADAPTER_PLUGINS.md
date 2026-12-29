# 下载 Adapter 插件

`scholar-fetch` 通过 `AdapterSpec` 把源特定的命令行参数、job 构造和沙箱运行时模块组合起来。内置的 `hf` 和 `gcs` 也使用同一接口。

## 注册方式

插件包在 `pyproject.toml` 中注册 `scholar_fetch.adapters` entry point：

```toml
[project.entry-points."scholar_fetch.adapters"]
example = "example_source.spec:EXAMPLE_SPEC"
```

entry point 可以指向：

- 一个 `AdapterSpec` 实例；
- 一个无参数即可实例化的 `AdapterSpec` 子类。

注册表使用 `spec.name` 作为命令名，建议 entry point 名称与它保持一致。发现结果会缓存在当前进程中；测试或长期运行的程序需要重新发现时可调用 `scholar_fetch.adapters.registry.clear_cache()`。

外部 adapter 不能覆盖内置的 `hf` 或 `gcs`，也不能使用 `status`、`doctor`、`auth` 等内置 CLI 命令名；重复的外部名称保留第一个发现的 spec。`name` 必须匹配 `[a-z][a-z0-9_-]*`，`module` 必须是合法 Python 模块名。entry point 加载失败、字段类型错误或缺少必需方法都会抛出 `ConfigError`。

## 实现 AdapterSpec

```python
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from scholar_fetch.adapters import AdapterSpec


class ExampleSpec(AdapterSpec):
    def __init__(self) -> None:
        super().__init__(
            name="example",
            module="example_source.runtime",
            default_host="example.org",
            runtime="python",
            endpoint_key=None,
            allowed_endpoints=("example.org",),
            version="1",
        )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("uri", help="example://object")

    def build_job(self, args: argparse.Namespace) -> dict[str, Any]:
        return {
            "source": self.name,
            "uri": args.uri,
            "include": getattr(args, "include", None),
            "exclude": getattr(args, "exclude", None),
            "workers": getattr(args, "workers", 4),
            "dry_run": getattr(args, "dry_run", False),
            "sha256": getattr(args, "sha256", None),
            "max_files": getattr(args, "max_files", None),
            "max_bytes": getattr(args, "max_bytes", None),
        }

    def default_destination(self, job: dict[str, Any]) -> Path:
        return Path("example-output")

    def validate_job(self, job: dict[str, Any]) -> None:
        if not job.get("uri"):
            raise ValueError("缺少 uri")

    def describe(self, job: dict[str, Any], result: dict[str, Any]) -> str:
        return str(job["uri"])


EXAMPLE_SPEC = ExampleSpec()
```

字段约定：

- `name`：CLI 子命令名称；建议与 entry point 名称一致。
- `module`：沙箱内执行的运行时模块名。基类的 `module_file()` 用 `importlib.util.find_spec()` 定位模块文件；`module_mount()` 只挂载顶层模块或包，因此 `example_source.runtime` 可以使用包内相对导入。不会挂载整个 site-packages；运行时依赖应放在同一顶层包内或使用标准库。
- `default_host`：默认 TLS 主机名；该主机必须已包含在所选 ScholarTool profile 的域名/映射中，插件不能扩展域名边界。
- `runtime`：`hf` 使用配置的 HF Python 环境；`python` 使用系统 Python。
- `endpoint_key`：ScholarTool profile 中保存端点的主机名键；没有端点配置时为 `None`。
- `allowed_endpoints`：允许的端点主机名元组；空元组表示不额外限制。
- `version`：可选的插件协议版本。
- `info_actions`：可选的元数据子命令元组；名称必须唯一且不能是保留的 `download` 或 `plan`。

`configure_parser()` 只添加源特定参数。`--include`、`--exclude`、`--max-workers`、`--max-files`、`--max-bytes`、`--timeout`、`--sha256`、`--atomic`、`--no-login` 和 `--allow-login` 由 CLI 统一添加，但 `build_job()` 应把其中属于 job 的字段写入任务字典。每个 job 必须包含 `"source": self.name`。

## 沙箱运行时模块

`module` 指向的模块必须提供：

```python
def fetch(job, dest=None):
    ...
    return result
```

- `job` 是 CLI 构造的 JSON 兼容字典。
- `dest` 是沙箱内的输出 `Path`；省略时可由实现选择默认路径。
- `dry_run` 为真时只做元数据枚举，不写下载内容。
- 返回字典必须是 JSON 兼容的，至少包含 `files` 列表。每个文件条目应包含相对 `path`、整数 `size`，以及该源需要的校验元数据。
- 模块作为下载进程运行时，必须在 stdout 输出一行以 `RESULT ` 开头、后接 JSON 的对象，例如：

```python
if __name__ == "__main__":
    import json
    from pathlib import Path

    request = json.loads(Path("/request.json").read_text())
    result = fetch(request["job"], Path("/out"))
    print("RESULT " + json.dumps(result), flush=True)
```

运行时只应访问 job 指定的公开源，不应记录 Token、Cookie、签名 URL 或其他凭据。沙箱会为所有 Python runtime 设置 `SSL_CERT_FILE` 和 `REQUESTS_CA_BUNDLE`，指向 ScholarTool 与系统 CA 合并后的临时证书束。
