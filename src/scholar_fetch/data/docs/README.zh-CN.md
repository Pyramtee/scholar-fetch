# scholar-fetch

[English](README.md)

`scholar-fetch` 是一个用于公开科研数据的沙箱化下载器。它在临时的、默认拒绝网络的命名空间中激活 **ScholarTool**，然后下载并校验公开的 Hugging Face 与 Google Cloud Storage 数据。

**ScholarTool 是必需核心；校园认证与具体学校解耦。** 默认 `manual` provider 适用于所有校园门户，少数学校可以额外启用自动登录 provider。

当前 ScholarTool v2.0.0 的域名边界见 [支持的数据源](docs/SUPPORTED_SOURCES.md)。

## 特性

- ScholarTool 网络通道，结合 Bubblewrap、seccomp 和网络命名空间隔离。
- 不修改宿主代理设置、`hosts`、证书库或全局 SSH 配置。
- Hugging Face 模型、数据集和 Space；支持多文件、目录、筛选、固定 commit 以及 Git/LFS 完整性校验。
- Google Cloud Storage 对象和递归前缀；支持固定 generation、Range 续传和 CRC32C 校验。
- 为 HF LFS 对象和 GCS 对象提供 aria2 风格的多连接 Range 下载。
- `--dry-run`、`--json` 和 `--debug` 诊断。
- 本地 SHA-256 清单与离线 `verify`。
- 由 `scholar-fetch runtime` 管理、按锁文件固定版本的可复现 HF runtime。
- 默认手动校园认证，可选自动 provider。
- 通过 `--atomic` 使用恢复 journal 实现原子发布。
- 引导式 `quickstart`、依赖 `setup`、`doctor --all` 和 shell 补全。
- 终端实时传输进度和速度，支持 `--quiet`/`--verbose`。
- 通过 `hf info`、`gcs ls` 和 `gcs stat` 查询元数据。
- 可复现的 `plan`/`apply` 工作流和按依赖顺序执行的串行批处理。
- 缓存统计、安全清理、任务列表和已完成任务清理。
- 无需凭据的校园门户检测，以及显式凭据后端检查。
- 通过 Python entry points 扩展校园 provider 和下载 adapter 插件。

## 安装

本项目从 GitHub 源码安装，请使用下面的 pip 或 pipx 方式。

沙箱需要 Linux、Bubblewrap、用户命名空间、nftables、slirp4netns、seccomp 和 Python 3.10 或更新版本。优先支持 Ubuntu 22.04/24.04 和 Debian 12/13。

### 从 Git 源码使用 pip 安装

```bash
sudo apt install bubblewrap nftables slirp4netns libseccomp2 \
  ca-certificates curl openssl dpkg git python3-venv python3-pip

git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[hf,auth]'
scholar-fetch --version
```

核心 CLI 没有第三方运行时依赖。`hf` extra 会把 `huggingface_hub` 安装到当前环境，供开发或显式使用；正常 HF 下载仍使用下面介绍的托管 runtime。`auth` extra 为自动校园 provider 提供 Python keyring 支持。

### 使用 pipx 从同一源码安装

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
pipx install --editable './.[hf,auth]'
scholar-fetch --version
```

如果 `scholar-fetch` 不在 `PATH` 中，运行 `pipx ensurepath` 并打开新 shell。

完整的平台、依赖和配置说明见 [安装与支持平台](docs/INSTALL.md)。

### 初始化配置

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch config validate
scholar-fetch doctor
scholar-fetch doctor --service hf
scholar-fetch doctor --service gcs
scholar-fetch runtime doctor
```

默认配置不包含学校身份、账号、密码或集群专用中转。用户配置保存在 `$XDG_CONFIG_HOME/scholar-fetch/site.json`，通常是 `~/.config/scholar-fetch/site.json`。

引导式只读检查和 shell 补全：

```bash
scholar-fetch quickstart
scholar-fetch setup --dry-run --json
scholar-fetch doctor --all --json
mkdir -p ~/.local/share/bash-completion/completions
scholar-fetch completion bash > ~/.local/share/bash-completion/completions/scholar-fetch
```

`quickstart` 不会安装软件包、登录或下载数据，只会为每个未完成的步骤建议下一条命令。`setup --dry-run` 打印供你审核的依赖安装命令。所需系统包安装好后，`setup --apply` 可以创建缺失的用户配置并准备托管 HF runtime；它不会运行 `sudo` 或登录。`doctor --all` 会检查 core、所有 adapter 和认证 provider。

## 可复现 HF Runtime

HF 下载使用由 SHA-256 锁文件固定的独立 Python runtime，不依赖宿主 conda 或虚拟环境：

```bash
scholar-fetch runtime doctor
scholar-fetch runtime ensure
scholar-fetch runtime repair
```

托管 runtime 缓存位于 `<cache_dir>/runtimes/hf/<lock-sha256>/venv`。如果显式设置 `hf_prefix`，也会使用同一锁文件校验该环境。选择和修复规则见 [HF runtime](docs/RUNTIME.md)。

## 校园认证

### 手动认证：所有校园默认可用

```bash
scholar-fetch campus list
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

工具会打开或打印校园门户。请在普通浏览器中完成认证；之后工具轮询下载通道，通道恢复后继续执行。验证码、MFA、扫码等交互步骤始终留在浏览器中，校园密码不会进入 `scholar-fetch`。

如果通道已经就绪，无需登录：

```bash
scholar-fetch status --json
```

### 无需凭据检测门户

```bash
scholar-fetch campus detect --json
```

检测在下载沙箱内发起不带凭据的 HTTPS 请求，只返回脱敏后的最终 URL、主机列表、重定向链、HTTP 状态和 provider 建议；不读取响应体、不发送 Cookie，也不返回查询字符串。同主机重定向最多跟随 3 跳；跨主机目标会以 `redirect_not_followed: true` 返回，不会继续跟随，也不会关闭证书校验。如果 TLS 拦截表明需要认证，结果会包含 `auth_required: true` 并以状态码 3 退出。默认仍是 `--no-login`；只有显式使用 `--allow-login` 时才允许调用已配置的 provider。

### 自动认证：可选 provider

```bash
python -m pip install -e '.[auth]'
scholar-fetch campus use fudan
scholar-fetch auth setup --check --json
scholar-fetch auth setup
scholar-fetch auth login --provider fudan
scholar-fetch auth logout
```

自动 provider 必须显式选择。`auto` 凭据后端优先使用 Python keyring，其次使用 `secret-tool`；两者都不可用时会失败，绝不会静默回退到明文文件。可在顶层或 `campus` 中把 `credential_store` 持久化为 `auto`、`keyring`、`secret-tool`、`file` 或 `none`。`auth setup --check` 只检查后端是否可用，不读取已保存的凭据；后端不可用时以状态码 3 退出并显示安装提示。不要通过命令行参数或环境变量传递密码。

默认情况下，下载不会调用登录 provider；只有提供 `--allow-login` 时才会在需要认证的情况下调用。详见 [校园认证](docs/CAMPUS.md) 和 [凭据管理](docs/CREDENTIALS.md)。

## Hugging Face 快速开始

```bash
# 预览文件和所需空间
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --dry-run

# 固定提交并校验外部 SHA-256
scholar-fetch hf download ylecun/mnist mnist/test-00000-of-00001.parquet \
  --repo-type dataset \
  --revision 77f3279092a1c1579b2250db8eafed0ad422088c \
  --sha256 d49fcf556ce25b002b302e318ce4a11098bbfe5d4499c3f35d7c72297c52374b \
  --local-dir ./data

# 下载多个文件
scholar-fetch hf download Qwen/Qwen2.5-0.5B-Instruct \
  config.json tokenizer_config.json --local-dir ./qwen --json
```

省略文件和筛选条件会下载整个仓库。仓库文件不会被执行。默认输出到当前目录下以仓库短名命名的目录，并保留仓库内的相对路径。

## Google Cloud Storage 快速开始

```bash
# 单个对象
scholar-fetch gcs download \
  gs://gcp-public-data--gnomad/intervals/exomes_high_coverage.auto.interval_list \
  --local-dir ./data

# 预览前缀下的匹配对象
scholar-fetch gcs download gs://gcp-public-data--gnomad/intervals/ \
  --recursive --include 'exomes_high_coverage.*' --dry-run --json
```

同时接受 `gs://bucket/object` 和无签名的 `https://storage.googleapis.com/bucket/object` URL。GCS 请求使用 `www.googleapis.com` 上的 Google JSON API；单个对象支持 `--generation`，并自动校验 CRC32C。目录下载必须显式使用 `--recursive`。详见 [GCS 下载](docs/GCS.md)。

## 多连接下载

HF LFS 对象和 GCS 对象支持 aria2 风格的按文件 Range 下载：

```bash
scholar-fetch hf download org/repo weights.safetensors \
  --connections 16 --min-split-size 8388608 --range-retries 3 \
  --local-dir ./data
```

`--connections auto|1..16` 默认为 `auto`；`--min-split-size` 默认为 8 MiB，
`--range-retries` 默认为 3（接受 `0..10`）。普通 HF Git blob、小文件和
`--connections 1` 使用单连接。如果服务器忽略 Range 请求，下载器会回退到单连接。
中断后，Range 控制文件和分片会保留在任务暂存目录的 `.cache/ranges/` 中用于续传；
`--dry-run --json` 可预览 Range 计划，但不会创建这些文件。组装后仍须通过最终
HF LFS SHA-256、GCS CRC32C/generation 或外部 `--sha256` 校验才会发布。

相同选项也适用于 `hf plan`/`gcs plan`、`apply` 和批处理任务 `args`。实测在
**16 个连接时最快（约 29.1–30.4 MB/s）**；32 个连接更慢，且超出 CLI 支持范围。
参数、续传规则、计划/批处理示例和完整基准见
[多连接下载](docs/MULTI_CONNECTION_ZH.md)。

## 校验、重试和原子发布

```bash
scholar-fetch verify ./data/.scholar-fetch/*/manifest.json
```

- 相同文件会复用；同名但内容不同的文件会保留并报告为冲突。
- 中断后重跑同一命令，可尽可能复用暂存数据。
- 固定 commit 或 generation 且清单完整时，会先在本地复验再复用。
- `--dry-run` 不写目标目录，但仍需读取仓库元数据。
- `--atomic` 启用发布 journal；发布失败时只回滚本任务创建的文件。不要删除 journal 来绕过恢复。
- 下载内容不会被执行。

## 元数据、计划、批处理和本地状态

```bash
# 查询元数据，不写输出目录
scholar-fetch hf info ylecun/mnist --repo-type dataset --json
scholar-fetch gcs ls gs://cloud-samples-data/storage/static-hosting/ --recursive --json
scholar-fetch gcs stat gs://cloud-samples-data/storage/static-hosting/index.html --json

# 保存已审核的预览，然后执行固定版本的计划
scholar-fetch hf plan ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data/mnist \
  --output ./mnist-plan.json
scholar-fetch apply ./mnist-plan.json

# 离线校验、预检或执行按依赖顺序运行的批处理文件
scholar-fetch batch ./jobs.json --validate --json
scholar-fetch batch ./jobs.json --dry-run --json
scholar-fetch batch ./jobs.json --apply --json

# 查看并保守清理可重建的本地状态
scholar-fetch cache info --json
scholar-fetch cache prune --older-than-days 30 --json
scholar-fetch jobs list --root ./data --json
scholar-fetch jobs clean --root ./data --json
```

清理命令默认都是 dry-run，只有提供 `--apply` 才会实际删除；它们不会选择清单或已发布的数据文件。文件格式和安全规则见 [下载计划与批处理](docs/PLANS_ZH.md) 和 [缓存与任务状态](docs/STATE_ZH.md)。

终端下载会显示进度、传输速度和 ETA。使用 `--quiet` 关闭进度，或使用 `--verbose` 获取更多诊断；`--json` 始终保证 stdout 是机器可读格式。

## 安全边界

- 仅支持匿名公开 HF 和 GCS 数据；私有仓库和需要认证的 Google 访问不在支持范围内。
- 下载沙箱不会继承私人 HF Token、Google 账号、代理或 SSH Agent。
- 手动认证不处理校园密码。
- 自动 provider 使用隔离的浏览器沙箱，具有独立 user/network namespace，只允许学校的认证 IP；不得记录凭据、页面内容或签名 URL。
- ScholarTool profile、源码、插件和本地配置属于同一信任边界。应按预期用途判断下载文件和同通道元数据的可信度。
- 沙箱不能防护被攻陷的宿主内核、管理员或同一用户攻击者。

完整模型见 [威胁模型](docs/THREAT_MODEL.md) 和 [安全策略](SECURITY.md)。

## 开发与测试

```bash
python -m pip install -e '.[dev,hf,auth]'
python -m pytest
ruff check src tests
mypy src/scholar_fetch
```

离线单元测试不得访问网络。沙箱集成测试需要显式启用，且不得在 CI 中使用真实校园凭据。测试分层、故障注入和性能检查见 [测试策略](docs/TESTING.md)，runner 要求和真实传输人工验收清单见 [沙箱集成 CI](docs/SANDBOX_CI.md)，贡献流程见 [贡献指南](CONTRIBUTING.md)。

## Provider 与 Adapter 插件

内置 provider 和 adapter 可以通过 Python entry points 扩展：

```toml
[project.entry-points.'scholar_fetch.providers']
my_school = 'my_package.provider:MyProvider'

[project.entry-points.'scholar_fetch.adapters']
my_source = 'my_package.adapter:MyAdapterSpec'
```

插件以 `scholar-fetch` 进程的权限运行，请只安装可信插件。Adapter 插件不能绕过 ScholarTool 的域名边界。详见 [Provider 插件](docs/PROVIDER_PLUGINS.md)、[Adapter 插件](docs/ADAPTER_PLUGINS.md) 和 [支持的数据源](docs/SUPPORTED_SOURCES.md)。

## 文档

- [安装与支持平台](docs/INSTALL.md)
- [快速开始](docs/QUICKSTART_ZH.md)
- [校园认证](docs/CAMPUS.md)
- [支持的数据源](docs/SUPPORTED_SOURCES.md)
- [多连接下载](docs/MULTI_CONNECTION_ZH.md)
- [下载计划与批处理](docs/PLANS_ZH.md)
- [缓存与任务状态](docs/STATE_ZH.md)
- [发布与产物验证](docs/RELEASING.md)
- [沙箱集成 CI](docs/SANDBOX_CI.md)
- [测试策略](docs/TESTING.md)
- [HF runtime](docs/RUNTIME.md)
- [凭据管理](docs/CREDENTIALS.md)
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
