# 从出错阶段开始

`--json` 写标准输出，`--debug` 写标准错误。报告问题时保留命令、退出码、阶段、仓库及提交号，隐去身份信息、票据、页面内容和签名链接。

| 命令 | 结果与下一步 |
| --- | --- |
| `scholar-fetch --version` | 确认应用版本；profile 版本和 ScholarTool 版本单独显示。 |
| `scholar-fetch config validate --json` | 校验本机配置和 profile。 |
| `scholar-fetch doctor --json` | 只检查核心依赖，不要求校园凭据。 |
| `scholar-fetch doctor --service hf --json` | 检查 HF Python、沙箱、TLS 和当前 provider 状态。 |
| `scholar-fetch doctor --service gcs --json` | 检查 CRC32C、沙箱、TLS 和当前 provider 状态。 |
| `scholar-fetch doctor --service auth --json` | 检查当前校园 provider 的依赖。 |
| `scholar-fetch tool test` | 检查命名空间、防火墙、raw socket 和 DoH TLS。 |
| `scholar-fetch tool inspect --json` | 查看 ScholarTool 选中的域名映射和 CA 指纹。 |
| `scholar-fetch campus list` | 查看可用 provider。 |
| `scholar-fetch auth status --json` | 查看当前认证状态，不提交凭据。 |
| `scholar-fetch auth setup` | 通过 keyring/secret-tool 保存自动 provider 凭据。 |
| `scholar-fetch auth logout` | 删除本地 provider 凭据。 |
| `scholar-fetch runtime doctor --json` | 检查托管 HF runtime，不创建或修改。 |
| `scholar-fetch runtime repair --json` | 按锁文件重建托管 HF runtime。 |
| `scholar-fetch auth login --portal-url URL` | 手动认证，适合所有校园。 |
| `scholar-fetch hf download … --dry-run --no-login --json` | 检查仓库 ID、类型、提交、文件、筛选和大小。 |
| `scholar-fetch gcs download … --dry-run --no-login --json` | 检查对象、generation、大小和 CRC32C。 |
| `scholar-fetch verify <manifest.json>` | 完全离线复验。 |

## 退出码

- `0`：成功；
- `1`：运行、配置、校验或认证失败；
- `2`：参数错误；
- `3`：通道尚未就绪或需要认证；
- `130`：用户中断。

## 常见情况

- `no netns`：检查内核和发行版的非特权用户命名空间设置。
- `no NAT`：检查 slirp4netns 和 libslirp。
- `TLS 校验未通过`：可能是校园认证入口，也可能是配置或证书变化。先运行 `auth status`，不要自动重复提交密码。
- HF `401/403`：仓库可能不允许匿名访问；不要尝试校园登录。
- GCS `401/403`：对象或前缀不允许匿名读取；不要尝试校园登录。
- `429`：降低 `--max-workers`，稍后重试。
- 同名不同内容：更换 `--local-dir`，工具不会覆盖原文件。
- 发布后崩溃：重跑原命令，journal 和 `output.recover_stage()` 会恢复双链接暂存文件；`--atomic` 任务失败时会回滚本任务创建的文件。

## 浏览器认证

手动认证由用户在普通浏览器完成，工具不接触密码。自动 provider 应提供脱敏状态；不要提交 CDP 日志、页面文本、Cookie 或凭据文件。
