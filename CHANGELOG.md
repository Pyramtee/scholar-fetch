# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
