# scholar-fetch

基于 **ScholarTool** 的沙箱化科研数据下载器。它在一个临时的、默认拒绝网络的命名空间中激活 ScholarTool，然后下载并校验 Hugging Face 与 Google Cloud Storage 公开数据。

**ScholarTool 是必需核心；校园认证与具体学校解耦。** 所有 ScholarTool 支持的校园网都可以通过手动认证使用，少数学校可以额外启用自动登录 provider。

## 特性

- ScholarTool 网络通道 + Bubblewrap/seccomp/网络命名空间隔离。
- 不修改宿主代理、hosts、证书库或全局 SSH 配置。
- HF：模型、数据集、Space、多文件、目录、筛选、固定 commit、Git/LFS 校验。
- GCS：单对象、递归前缀、generation、Range 续传、CRC32C。
- `--dry-run`、`--json`、`--debug`。
- 本地 SHA-256 清单与离线 `verify`。
- 默认手动校园认证，不读取或保存校园密码。
- 复旦自动登录作为可选 provider，其他学校可逐步加入。

## 安装

### 从源码安装

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
python3 -m pip install -e '.[dev,hf,auth]'
scholar-fetch --version
```

运行沙箱需要 Linux、Bubblewrap、用户命名空间、nftables、slirp4netns、seccomp 和 Python 3.10+。HF 通道默认使用工具管理的可复现 runtime；也可以通过 `hf_prefix` 显式指定已有环境。

完整的平台和依赖说明见 [docs/INSTALL.md](docs/INSTALL.md)。

### 初始化配置

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch doctor
scholar-fetch doctor --service hf
scholar-fetch doctor --service gcs
scholar-fetch runtime doctor
```

默认配置不包含任何学校信息，也不依赖特定集群主机。真实配置保存在 `$XDG_CONFIG_HOME/scholar-fetch/site.json`，默认是 `~/.config/scholar-fetch/site.json`。

## 可复现 HF Runtime

HF 默认使用带 SHA-256 锁文件的独立 runtime，不依赖宿主 conda/venv：

```bash
scholar-fetch runtime doctor
scholar-fetch runtime ensure
scholar-fetch runtime repair
```

缓存位于 `<cache_dir>/runtimes/hf/<lock-sha256>/venv`。显式设置 `hf_prefix` 时会按同一锁文件校验版本。

## 校园认证

### 手动认证：所有校园默认可用

```bash
scholar-fetch campus list
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

工具会打开或打印校园认证页面；用户在普通浏览器中完成认证后，工具轮询下载通道。验证码、MFA、扫码等流程由用户完成，密码不会进入 scholar-fetch。

自动 provider 的凭据建议存入系统 keyring：

```bash
python3 -m pip install -e '.[auth]'
scholar-fetch auth setup
scholar-fetch auth logout
```

`auto` 后端优先 Python keyring，其次 `secret-tool`，不会静默回退明文文件。

如果当前通道已经就绪，无需认证：

```bash
scholar-fetch status --json
```

### 自动认证：可选 provider

```bash
scholar-fetch campus use fudan
scholar-fetch auth login --provider fudan
```

自动 provider 必须显式启用，凭据不应通过命令行参数传入。新的学校可以按 [docs/PROVIDERS.md](docs/PROVIDERS.md) 添加 provider。

## Hugging Face

```bash
# 预览文件和所需空间
scholar-fetch hf download ylecun/mnist --type dataset \
  --include 'mnist/*.parquet' --dry-run

# 固定提交并校验外部 SHA-256
scholar-fetch hf download ylecun/mnist mnist/test-00000-of-00001.parquet \
  --repo-type dataset \
  --revision 77f3279092a1c1579b2250db8eafed0ad422088c \
  --sha256 d49fcf556ce25b002b302e318ce4a11098bbfe5d4499c3f35d7c72297c52374b \
  --local-dir ./data

# 多文件
scholar-fetch hf download Qwen/Qwen2.5-0.5B-Instruct \
  config.json tokenizer_config.json --local-dir ./qwen --json
```

省略文件和筛选条件会下载整个仓库。仓库文件不会被执行。默认目录是当前目录下的仓库短名，并保留仓库内的相对路径。

## Google Cloud Storage

```bash
# 单个对象
scholar-fetch gcs download \
  gs://gcp-public-data--gnomad/intervals/exomes_high_coverage.auto.interval_list \
  --local-dir ./data

# 预览目录中的匹配对象
scholar-fetch gcs download gs://gcp-public-data--gnomad/intervals/ \
  --recursive --include 'exomes_high_coverage.*' --dry-run --json
```

支持 `gs://` 和无签名的 `storage.googleapis.com` HTTPS 地址。GCS 使用 `--generation` 固定对象版本，并自动校验 CRC32C。详细说明见 [docs/GCS.md](docs/GCS.md)。

## 校验与重试

```bash
scholar-fetch verify ./data/.scholar-fetch/*/manifest.json
```

- 同名同内容复用；同名不同内容保留原文件并报错。
- 中断后重跑原命令可继续使用暂存数据。
- 固定 commit/generation 且有完整清单时，会先复验本地文件再复用。
- `--dry-run` 不写目标目录，但仍需要访问仓库元数据。
- `--no-login` 是默认行为；只有 `--allow-login` 才会调用校园 provider。
- `--atomic` 启用发布 journal；失败时只回滚本任务创建的文件。

## 安全边界

- 下载内容不执行。
- 不继承私人 HF Token、Google 账号、代理或 SSH Agent。
- 仅支持匿名公开 HF/GCS 数据。
- 手动认证不接触校园密码。
- 自动认证 provider 复用通用 `sandbox/browser_sandbox.py`，将浏览器放入独立 user/network namespace，只放行学校认证 IP，并且不得记录凭据、页面内容或签名 URL。
- ScholarTool profile、源码和本机配置属于同一信任边界；下载数据及同通道元数据仍需按用途判断可信度。

## 开发

```bash
python3 -m pip install -e '.[dev,hf,auth]'
python3 -m pytest
ruff check src tests
```

离线单元测试不应访问网络。沙箱集成测试需要显式启用，并且不能在 CI 中放入校园凭据。

## Provider 与 Adapter 插件

内置实现之外，可通过 Python entry points 扩展：

```toml
[project.entry-points.'scholar_fetch.providers']
my_school = 'my_package.provider:MyProvider'

[project.entry-points.'scholar_fetch.adapters']
my_source = 'my_package.adapter:MyAdapterSpec'
```

分别见 [Provider 插件](docs/PROVIDER_PLUGINS.md) 和 [Adapter 插件](docs/ADAPTER_PLUGINS.md)。

## 文档

- [安装与支持平台](docs/INSTALL.md)
- [可复现 HF Runtime](docs/RUNTIME.md)
- [凭据管理](docs/CREDENTIALS.md)
- [校园认证模型](docs/CAMPUS.md)
- [新增校园 provider](docs/PROVIDERS.md)
- [Provider 插件](docs/PROVIDER_PLUGINS.md)
- [Adapter 插件](docs/ADAPTER_PLUGINS.md)
- [程序结构](DESIGN.md)
- [威胁模型](docs/THREAT_MODEL.md)
- [JSON 输出约定](docs/JSON.md)
- [故障排查](docs/DEBUG.md)
- [版本更新和回退](docs/UPGRADE.md)
- [安全策略](SECURITY.md)
- [贡献指南](CONTRIBUTING.md)

## License

MIT，见 [LICENSE](LICENSE)。

本项目独立于 ScholarTool 和各高校，不代表其官方立场。使用校园自动认证 provider 前，请遵守所在学校的网络与认证政策。
