# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- 扩大故障注入覆盖：HF/GCS 续传、计划版本固定、发布 journal 恢复、批量离线校验、沙箱插件、门户探测、缓存清理和 release verifier。
- 默认 pytest 增加进程内 DNS/IPv4/IPv6 网络防护，并新增测试策略文档。
- aria2 风格多连接下载：`--connections auto|1..16`、`--min-split-size`、`--range-retries`、Range 控制文件续传、单连接回退和 dry-run Range 计划。

### Fixed

- 损坏的完整 LFS partial 现在会删除后重新完整下载，不再错误减少进度总量。
- 递归 GCS plan 要求每个文件完整固定 size、generation 和 CRC32C。
- Plan 目标路径会拒绝现存路径组件中的符号链接，不再把符号链接解析掉。
- 发布恢复正确识别 manifest 提交点，并保留不一致的 journal 现场。
- Quickstart 使用统一的 explicit/environment/XDG 配置路径解析。
- 凭据载荷超过存储上限时在访问后端前失败。
- 批量离线校验移到配置加载之前，并复用 adapter parser、稳定堆排序和严格目标可写性检查。
- 插件 bootstrap 保留正确的 `__main__` 身份，Python adapter 获得完整 CA 环境，registry 拒绝保留操作名和非法 info actions。
- 门户探测强制证书/主机名校验，并正确限制第四次重定向。
- 缓存清理在删除前重新验证 journal；release verifier 拒绝符号链接、特殊归档成员和超限归档。
- JSON 模式将 provider/plugin 的意外 stdout 转发到 stderr，`auth_required` 退出码统一为 3，completion 不再加载配置。
- Channel 强化 progress 事件校验、日志脱敏/截断、子进程清理和 profile 目标完整性检查。
- 包缓存校验 SHA-256 路径键并使用原子临时文件；指南渲染改用标准库 HTMLParser，避免正则布局脆弱性。
- Fudan 认证端点使用正确的校园 SNI 并加载 ScholarTool CA，修复自动登录恒返回 `unsupported` 的问题。
- HF 复用本地文件时清零 `download_bytes` 和 `transfer_seconds`；进度完成事件不再重复输出。

## [0.2.0] - 2026-12-28

### Changed

- 重构校园 provider：ScholarTool 保持为核心，默认 `manual` 支持所有校园手动认证，复旦自动登录改为可选 provider。
- 移除 GA100 默认依赖，公开包默认直连下载；本机配置迁移到 XDG 用户目录。
- 动态选择 Python、stdlib 和 multiarch；GCS 优先使用系统 Python，HF 使用独立 `hf_prefix`。
- 采用 `src` 布局并提供 `scholar_fetch.cli:main` console entry point；核心包不要求第三方运行时依赖。
- 将版本 profiles、打包文档和校园浏览器脚本作为 package data 发布，安装后的命令不再依赖源码树中的同名文件。
- 统一离线测试、静态检查、构建和 wheel 冒烟检查，覆盖 Ubuntu 22.04/24.04 与 Python 3.10–3.12。

### Added

- Provider 与 Adapter entry-point 插件发现，外部学校/下载源无需修改核心分发。
- 通用浏览器网络沙箱 `sandbox/browser_sandbox.py`，自动认证 provider 可复用。
- keyring/secret-tool/显式文件凭据后端，以及 `auth setup`、`auth logout`。
- 发布 journal、fsync、崩溃恢复和可选 `--atomic` 回滚。
- 带 SHA-256 锁文件的托管 HF runtime，以及 `runtime doctor/ensure/repair`。
- Hugging Face optional extra：`huggingface_hub>=0.20,<2`；认证 extra：`keyring>=25`。
- 带 schema 版本的 manifest、稳定 JSON 错误对象和离线复验；摘要错误与输出冲突映射到专用错误码。
- 统一 provider 诊断契约，并将 CLI 的 `--profile` 覆盖传递到自动认证 provider。
- `quickstart`、`setup`、`doctor --all`、shell completion、实时进度/测速、`--quiet`/`--verbose`。
- `hf info`、`gcs ls`、`gcs stat`、可固定 HF commit/GCS generation 的 `plan`/`apply`，以及依赖感知的串行 `batch`。
- `cache info/prune`、`jobs list/clean`、无凭据门户检测和凭据 backend 预检。
- arm64 ScholarTool profile 与架构相关浏览器依赖；英文安装、quickstart、校园认证和支持来源文档。
- CI、CodeQL、secret scan、Dependabot 和 tag release workflows；release 同时生成 SHA-256 校验清单。
- 锁定开发依赖、真实沙箱集成 workflow、SBOM、GitHub provenance 和可选 minisign 签名；不发布 PyPI。
- 手动 Release rehearsal workflow、arm64 离线 CI、中文快速开始/计划/状态文档，以及沙箱 runner 验收清单。
- 进度事件节流与最终刷新、TLS 1.2 最低版本、插件包导入与 CA 配置修复。
- 持久化 `secret-tool` 凭据后端、离线 `batch --validate`、provider 凭据能力声明。
- 安全策略、贡献指南、行为准则和 MIT 许可证。

### Security

- 明确公开、匿名下载范围，不读取私人 Hugging Face Token，不使用 Google 账号或计费项目。
- 默认手动认证不接触校园密码；自动 provider 显式启用，浏览器使用临时配置、独立网络命名空间并按需退出。
- Provider 继续默认失败关闭，只允许显式配置的域名、地址、版本和校验信息。
