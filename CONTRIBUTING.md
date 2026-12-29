# Contributing

感谢参与 `scholar-fetch`。本项目优先保持核心运行库仅依赖 Python 标准库，并把外部 provider、沙箱和凭据处理限制在清晰边界内。

## 开发环境

需要 Python 3.10 或更高版本。建议在仓库内创建虚拟环境并安装开发依赖：

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev,hf]"
```

`hf` extra 只在开发 Hugging Face provider 时需要；核心包和 GCS provider 不应引入第三方运行时依赖。不要提交虚拟环境、缓存、`site.json` 或任何真实凭据。

## 本地检查

提交前至少运行：

```bash
python -m pytest
ruff check src tests
mypy src/scholar_fetch
python -m build
```

离线测试使用 `python3 -m pytest`，应通过临时目录、伪造传输和模拟浏览器覆盖逻辑，不得访问真实账号、校园服务、Hugging Face 或 GCS。需要网络的集成测试必须显式启用，并且不能使用真实校园凭据。测试分层、故障注入和性能检查见 [docs/TESTING.md](docs/TESTING.md)；真实沙箱 runner 的要求和人工传输验收清单见 [docs/SANDBOX_CI.md](docs/SANDBOX_CI.md)。

构建后可在干净虚拟环境中检查 wheel：

```bash
python -m venv /tmp/scholar-fetch-wheel-test
/tmp/scholar-fetch-wheel-test/bin/python -m pip install dist/*.whl
/tmp/scholar-fetch-wheel-test/bin/scholar-fetch --version
/tmp/scholar-fetch-wheel-test/bin/scholar-fetch --help
```

新增 JSON 配置、Markdown 文档或浏览器脚本时，请同时检查 `pyproject.toml` 的 package data 和 `MANIFEST.in`，确保 wheel 与 sdist 都包含所需文件。

## Provider 开发

新增或修改 provider 时，请遵循以下约定：

1. **默认失败关闭。** 只允许显式配置的域名、地址和版本；拒绝重定向、签名 URL、路径穿越、符号链接和特殊文件。
2. **核心零第三方依赖。** provider 专用依赖放在 optional extra 中并延迟导入；核心 CLI、清单、校验和发布流程继续使用标准库。
3. **先预检再传输。** 支持 dry-run、明确的版本固定、大小/摘要校验，以及可安全重试的续传状态。
4. **隔离认证。** 不把凭据传给下载进程，不记录密码或 Token；浏览器仅获得完成一次登录所需的最小信息和生命周期。
5. **不修改宿主。** 不修改全局代理、hosts、证书库或系统服务；所有临时状态放入私有临时目录或项目缓存。
6. **离线测试覆盖边界。** 使用 fake transport 测试成功、4xx/5xx、短读、摘要不符、续传冲突、恶意路径和 provider 隔离；无需真实网络。

校园认证、版本配置和浏览器脚本的改动还应参考 `AGENTS.md`、`DESIGN.md`、`docs/PROVIDERS.md` 与打包后的 `docs/` 文档。新增学校时实现独立的 `campus` provider，不要修改 ScholarTool、HF 或 GCS 核心。涉及安全模型、凭据位置或可信边界时，请同步更新 `SECURITY.md`。

## 提交与发布

- Pull Request 应保持单一主题，并说明测试方式。
- 用户可见改动请更新 `CHANGELOG.md`。
- CI 会覆盖 Ubuntu 22.04/24.04 和 Python 3.10/3.11/3.12，并执行测试、Ruff、mypy、构建和 wheel 冒烟检查。
- 发布使用 `v*` tag。release workflow 会构建 sdist/wheel、运行测试、生成 `SHA256SUMS` 并创建 GitHub Release。
- PyPI 发布可在配置好 trusted publisher 后增加独立 OIDC job；不要在仓库中保存 PyPI token。

## 行为准则

参与本项目时请遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。安全问题请按照 [SECURITY.md](SECURITY.md) 私密报告。
