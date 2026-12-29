# 程序结构与信任边界

`scholar-fetch` 只做参数解析、配置加载和调度。ScholarTool 是必需网络核心；校园认证通过 provider 接入，与 HF/GCS 下载适配器分离。

## 模块结构

| 要改什么 | 由哪里控制 |
| --- | --- |
| 本机路径、缓存、校园 provider、超时 | `config.py`、用户 `site.json` |
| ScholarTool 版本、包摘要、DoH、网关、CA、域名 | `profiles/v2.json` |
| 公开依赖下载、缓存和 SSH 拉包 | `packages.py` |
| ScholarTool 激活、TLS 状态、下载沙箱调度 | `channel.py` |
| 网络命名空间、防火墙、Bubblewrap、seccomp | `sandbox/net.py` |
| 沙箱内激活、证书和适配器启动 | `sandbox/probe.py` |
| 校园认证 provider 与插件发现 | `campus/` |
| 下载 Adapter 规范与插件发现 | `adapters/` |
| HF 清单、Git/LFS 校验和下载 | `hf_adapter.py` |
| GCS 对象、分页、generation、Range、CRC32C | `gcs_adapter.py` |
| 可复现 HF runtime 与锁文件 | `runtime.py`、`data/requirements-hf.lock` |
| keyring/secret-tool/显式文件凭据 | `credentials.py` |
| 发布 journal、清单、复验和崩溃恢复 | `output.py` |
| 自动认证浏览器网络沙箱 | `sandbox/browser_sandbox.py` |
| 命令和文档发现 | `cli.py`、`guides.py` |

## 数据流

1. CLI 加载用户配置和 ScholarTool profile，校验参数与目标目录。
2. `Channel` 在临时目录中准备 ScholarTool 和helper，并写入沙箱所需的 `site.json`/`profile.json`。
3. `sandbox/net.py` 创建用户/网络命名空间、slirp4netns 和默认丢弃的 nftables 规则，只允许选定 IPv4 的 TCP 443。
4. Bubblewrap 以只读运行库和私有暂存目录启动 `probe.py`。ScholarTool 二进制先核对 SHA-256，再在沙箱内激活。
5. 宿主只接收选定域名的地址和已核对 DER 指纹的公有证书，不安装证书、不修改 hosts。
6. `Channel.status()` 只做 TLS 握手。TLS 拦截转为 `AuthenticationRequired`，由 campus provider 判断。
7. 手动 provider 打开校园门户并等待用户；自动 provider 复用通用浏览器网络沙箱。凭据由 keyring/secret-tool 或显式文件后端提供，认证后重新检查通道。
8. 第二层沙箱只获得选中的映射、证书、一个 Adapter 模块、请求参数和私有暂存目录。Adapter 通过 entry point 注册，沙箱统一挂载为 `/adapter.py`。
9. HF 默认使用按锁文件创建的托管 runtime；沙箱挂载其 site-packages，并通过 bootstrap 注入导入路径。GCS 使用系统 Python。
10. 文件在宿主校验大小、Git blob/LFS SHA/CRC32C/外部 SHA-256 后发布。`--atomic` 启用 journal 和失败回滚；manifest 写入后 fsync。
11. 每个输出目录使用 `.scholar-fetch/lock` 加锁。发布崩溃残留可通过 journal、inode 与摘要恢复或回滚。

## 校园 Provider

所有 provider 实现同一接口：

```python
status(ctx) -> ready | login_required | unsupported | failed
login(ctx) -> {state, message?, submitted?}
inspect(ctx) -> dict
```

- `manual`：默认 provider，不接触密码，适用于所有校园。
- `fudan`：可选自动登录 provider，保留原有表单自动化。
- 新学校通过新增 provider 扩展，不应修改 HF/GCS 或 ScholarTool 核心。
- Provider 可通过 `scholar_fetch.providers` entry points 注册。

## 下载 Adapter

Adapter 规范定义参数解析、job 构造、校验、默认目录和沙箱模块位置。内置 HF/GCS 与外部 adapter 使用同一注册表；沙箱不直接依赖具体源名称。

- 外部 adapter 通过 `scholar_fetch.adapters` entry points 注册。
- Adapter 模块在沙箱内统一挂载为 `/adapter.py`。
- HF runtime 使用 `/hf_bootstrap.py` 注入托管 site-packages；其他 Adapter 使用系统 Python。

## 信任边界

1. **宿主边界**：CLI 读取用户配置、缓存和输出目录；下载内容不执行。
2. **ScholarTool 边界**：官方二进制在独立沙箱中运行，先校验固定 SHA-256。
3. **校园认证边界**：手动认证由用户在普通浏览器完成；自动 provider 必须使用独立进程组和网络隔离。
4. **下载边界**：HF/GCS 只能访问选定域名/IP，不继承 Token、代理、SSH Agent 或 Google 账号。
5. **发布边界**：暂存文件校验后通过目录句柄发布，拒绝符号链接、特殊文件和同名冲突。

## 已知限制

- 当前沙箱面向 Linux，依赖用户命名空间、Bubblewrap、nftables 和 seccomp。
- 校园自动登录不能覆盖验证码、MFA 和所有表单；这些场景回退到手动认证。
- 多文件发布不是单次原子事务，但提供 journal/manifest 与崩溃恢复。
- ScholarTool profile、源码和本机配置同等可信；公共 release 应签名并提供校验和。
