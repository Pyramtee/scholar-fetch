# 校园 Provider 插件

除内置的 `manual` 和 `fudan` 外，`scholar-fetch` 会通过 Python entry point 发现外部校园认证 provider。插件与 ScholarTool、HF/GCS 下载核心解耦，只需实现 `CampusProvider` 接口。

## 实现 Provider

在插件包中继承 `scholar_fetch.campus.base.CampusProvider`：

```python
from typing import Any

from scholar_fetch.campus.base import CampusProvider, ProviderContext


class ExampleProvider(CampusProvider):
    name = "example"

    def status(self, ctx: ProviderContext) -> str:
        return "login_required"

    def login(self, ctx: ProviderContext) -> dict[str, Any]:
        # 执行一次认证流程，或回退到手动认证。
        return {"state": "login_required"}

    def inspect(self, ctx: ProviderContext) -> dict[str, Any]:
        return {"provider": self.name}
```

要求：

- `name` 必须是非空字符串；
- `requires_credentials` 默认为 `False`；需要 `scholar-fetch` 检查和保存凭据的 provider 应显式设为 `True`；
- `required_tools` 默认为空元组；需要额外系统工具的 provider 应列出工具名称；
- `status`、`login` 和 `inspect` 必须是可调用方法；
- entry point 可以导出 `CampusProvider` 子类，也可以导出其实例；
- 导出子类时，该类必须能够无参数实例化。

## 注册 Entry Point

在插件包的 `pyproject.toml` 中注册到 `scholar_fetch.providers` 组：

```toml
[project.entry-points.'scholar_fetch.providers']
example = 'my_package.provider:ExampleProvider'
```

其中 `example` 是 entry point 名称，`my_package.provider:ExampleProvider` 是导入路径。实际注册的 provider 名称来自实例的 `name` 属性，而不是 entry point 名称。

如果要导出实例而不是类，可以改为：

```toml
[project.entry-points.'scholar_fetch.providers']
example = 'my_package.provider:provider'
```

并确保模块中存在 `provider = ExampleProvider()`。

安装插件后即可使用：

```bash
python -m pip install /path/to/my-campus-provider
scholar-fetch campus list
scholar-fetch campus use example
```

## 发现与缓存规则

- 第一次调用 `get_provider()` 或 `list_providers()` 时扫描 `scholar_fetch.providers`，结果缓存在当前进程内；安装、卸载或升级插件后需重启命令。
- 内置 `manual` 和 `fudan` 始终保留，外部 provider 不能覆盖它们。
- 同名外部 provider 不重复注册，先发现的 entry point 生效。
- 类 entry point 只实例化一次；实例 entry point 直接复用该实例。
- entry point 加载失败、目标类型不正确、名称无效或接口不完整时，会抛出包含 entry point 名称和导入路径的 `ConfigError`，不会静默跳过。
- entry point 发现本身失败时也会抛出 `ConfigError`，并注明 entry point 组名。

插件代码会在 `scholar-fetch` 进程内执行，因此只应安装可信来源的插件。
