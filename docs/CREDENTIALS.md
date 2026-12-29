# 校园凭据管理

`scholar_fetch.credentials` 为自动校园登录 provider 提供统一的凭据存储。默认后端是 `auto`：先使用 Python `keyring`，不可用时尝试 `secret-tool` CLI。`auto` **不会**回退到明文文件；两个安全后端都不可用时会抛出 `ConfigError`。

## 手动认证不需要凭据

默认的 `manual` provider 不读取、不保存、不提交校园账号或密码。用户在普通浏览器中完成认证，因此验证码、MFA 和扫码流程不受凭据存储配置影响。

```json
{
  "campus_provider": "manual",
  "credential_store": "none",
  "campus": {
    "portal_url": "https://your-campus.example.edu.cn"
  }
}
```

即使保留 `credential_store: "auto"`，手动认证也不会访问凭据后端。

## 后端选择

配置项：

- `credential_store`：`auto`、`keyring`、`file` 或 `none`，默认 `auto`。
- `credential_file`：明文兼容文件的路径；只在显式选择 `file` 时使用。
- `config_dir`：默认 `$XDG_CONFIG_HOME/scholar-fetch`，未设置 `XDG_CONFIG_HOME` 时为 `~/.config/scholar-fetch`。

`campus` 可以覆盖 `credential_store` 和 `credential_file`，用于为单个 provider 使用不同后端。`null` 表示继承顶层配置。旧的 `campus.credentials_file` 仍作为 `campus.credential_file` 的兼容别名；两者同时存在时优先使用新名称。

推荐配置：

```json
{
  "campus_provider": "fudan",
  "credential_store": "auto",
  "credential_file": null,
  "campus": {}
}
```

### `auto`

1. 导入并初始化 Python `keyring`，使用可用的系统 keyring backend；
2. 如果 Python keyring 不可用，使用 PATH 中的 `secret-tool`；
3. 如果两者都不可用，抛出 `ConfigError`。

Python keyring 是可选依赖，不是 `scholar-fetch` 的核心运行依赖。`secret-tool` 需要已安装、可执行且能够访问用户的秘密服务。keyring 已可用但凭据不存在时，`auto` 不会改查 `secret-tool`，以免掩盖配置错误；只有 keyring 不可用或实际操作失败时才尝试 CLI。

### `keyring`

显式只使用 Python keyring。每个 provider 使用固定条目：

- service：`scholar-fetch:campus:<provider>`
- username：`credentials`
- value：JSON `{"account":"...","password":"..."}`

### `secret-tool`

`secret-tool` 不是独立的配置值，只是 `auto` 的第二选择。CLI 使用与 keyring 相同的 service、username 和 JSON 载荷。写入时 JSON 通过标准输入传递，不出现在命令行参数、日志或错误输出中。

### `file`

只有显式设置 `credential_store: "file"` 才会读取或写入明文文件。默认路径为 `config_dir/uis.json`，也可由顶层 `credential_file` 或 `campus.credential_file` 指定。

文件模式要求严格：

- 父目录必须是当前用户所有的 `0700` 目录；写入时不存在会创建；
- 文件必须是当前用户所有的 `0700` 普通文件；
- 文件必须只有一个硬链接；
- 拒绝符号链接，打开时使用 `O_NOFOLLOW`；
- 写入使用同目录临时文件、`fsync` 和原子替换；
- JSON 格式为 `{"account":"...","password":"..."}`，兼容旧 `uis.json`。

`0700` 只限制本机其他用户访问，**不加密内容**。密码仍会以明文落在磁盘上，并可能进入编辑器备份、文件同步、磁盘快照或备份介质。因此自动 provider 推荐 keyring；`file` 仅用于明确接受该风险的旧环境。不要通过命令行参数、环境变量或日志传递密码。

### `none`

`none` 禁用凭据存储。保存、读取和删除操作都会抛出 `ConfigError`，也不会访问 keyring、`secret-tool` 或文件。

## CLI

```bash
scholar-fetch auth setup
scholar-fetch auth logout
scholar-fetch doctor --service auth --json
```

`auth setup` 通过隐藏输入读取密码并保存到当前 provider 的后端；`manual` provider 会直接返回 `not_required`。

## Python API

```python
from scholar_fetch.credentials import (
    credential_backend_status,
    delete_credentials,
    load_credentials,
    read_credentials_file,
    store_credentials,
)

store_credentials("fudan", account, password, config)
credentials = load_credentials("fudan", config)
credentials = load_credentials("fudan", config, account=account)
delete_credentials("fudan", config)
status = credential_backend_status(config)
```

- `store_credentials(provider, account, password, config)`：保存或替换该 provider 的单一凭据。
- `load_credentials(provider, config, account=None)`：返回 `{"account": ..., "password": ...}`。可选 `account` 用于检查已保存账号是否一致，不匹配时抛出 `ConfigError`。
- `delete_credentials(provider, config, account=None)`：删除凭据。条目不存在时是幂等操作；提供 `account` 时会先检查账号。
- `read_credentials_file(path)`：按上述安全规则读取旧 `0700` JSON 文件。
- `credential_backend_status(config)`：只检查后端选择，不读取任何凭据。

状态字典包含：

```json
{
  "backend": "auto",
  "selected": "keyring",
  "available": true,
  "source": "default",
  "credential_file": "/home/user/.config/scholar-fetch/uis.json",
  "credential_file_source": "default",
  "detail": null
}
```

`selected` 可能是 `keyring`、`secret-tool`、`file`、`none` 或 `null`。`available` 表示后端机制是否可用，不表示已经保存了凭据；`source` 表示后端配置来自 `campus`、`config` 还是 `default`。`credential_file_source` 还区分 `campus.credential_file`、旧别名 `campus.credentials_file`、顶层 `credential_file` 和默认路径。

所有错误消息均不包含密码或后端返回的原始输出。provider 应继续遵守“先验证认证入口、最多提交一次、不记录页面或凭据”的安全要求。

## 测试

```bash
python3 -m pytest tests/test_credentials.py
python3 -m ruff check src/scholar_fetch/credentials.py tests/test_credentials.py
python3 -m mypy src/scholar_fetch/credentials.py
```

测试使用 mock keyring、mock `secret-tool` 和临时目录中的伪凭据，不访问真实keyring、秘密服务或校园账号。
