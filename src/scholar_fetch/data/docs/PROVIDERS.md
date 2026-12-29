# 新增校园 Provider

新增学校不应修改 ScholarTool、HF 或 GCS 核心。实现 `scholar_fetch.campus.base.CampusProvider` 并在注册表中登记即可。

## 接口

```python
class CampusProvider:
    name = "example"

    def status(self, ctx: ProviderContext) -> str:
        ...

    def login(self, ctx: ProviderContext) -> dict:
        ...

    def inspect(self, ctx: ProviderContext) -> dict:
        ...
```

`ProviderContext` 包含：

- `channel`：已激活的 ScholarTool 通道；
- `config`：本机配置字典；
- `debug`：是否输出诊断；
- `portal_url`：命令行或配置中的门户 URL；
- `timeout`：认证等待超时。

## 手动优先

如果无法安全自动化，provider 应回退到手动认证：

1. 返回 `login_required`；
2. 打开或打印门户 URL；
3. 轮询 `ctx.channel.status()`；
4. 不读取密码。

## 自动登录要求

自动 provider 必须：

- 显式启用；
- 使用 `start_new_session=True` 和 process group 清理；
- 把浏览器放入独立网络命名空间，只允许学校门户 IP；内置实现可参考 `campus/fudan_sandbox.py`，使用 `unshare --map-current-user --keep-caps` 保持非 root UID，并通过 slirp4netns 放行认证 IP；
- 不记录 CDP 数据、页面文本、URL、Cookie 或凭据；
- 在提交前验证 origin；
- 最多提交一次；
- 遇到验证码、MFA、扫码或页面结构变化时停止；
- 优先使用 keyring 或交互式输入；当前复旦 provider 为兼容旧环境仍支持严格的 0700 JSON 凭据文件，但不应视为默认推荐。

## 测试

至少覆盖：

- `ready` 状态不触发登录；
- 非认证 TLS 错误不触发登录；
- 错误 origin 不填表；
- 最多提交一次；
- 超时和子进程清理；
- 日志脱敏；
- 手动回退。

## 注册

内置 provider 在 `campus/registry.py` 中登记；外部 provider 可通过 `scholar_fetch.providers` entry point 注册，详见 [Provider 插件](PROVIDER_PLUGINS.md)。不要在新 provider 中复制 HF/GCS 下载逻辑。
