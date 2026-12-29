# 快速开始

本指南通过 ScholarTool 沙箱下载 Hugging Face 或 Google Cloud Storage 的匿名公开数据。完整来源和域名策略见 [支持的数据源](SUPPORTED_SOURCES.md)。

## 1. 从源码安装

请从 Git 源码安装：

```bash
git clone https://github.com/Pyramtee/scholar-fetch.git
cd scholar-fetch
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[hf,auth]'
scholar-fetch --version
```

系统依赖和 pipx 替代安装方式见 [安装与支持平台](INSTALL.md)。

## 2. 引导式环境检查

```bash
scholar-fetch quickstart
scholar-fetch setup --dry-run --json
scholar-fetch doctor --all --json
```

`quickstart` 是交互式只读检查，不会安装软件包、登录或下载数据；它为未完成的步骤建议下一条命令。`setup --dry-run` 只打印系统包安装计划。安装好缺失的系统包后，`setup --apply` 可以创建缺失的用户配置并准备托管 HF runtime；它不会运行 `sudo` 或登录。

`doctor --all` 除 core 检查外，还会运行所有 adapter 的沙箱和通道检查，以及认证 provider 检查。`login_required` 结果以状态码 3 退出，表示需要校园认证，不代表安装失败。

生成所用 shell 的补全脚本：

```bash
scholar-fetch completion bash
scholar-fetch completion zsh
scholar-fetch completion fish
```

## 3. 初始化并检查配置

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch config validate
scholar-fetch doctor
scholar-fetch doctor --service hf
scholar-fetch doctor --service gcs
scholar-fetch runtime doctor
```

默认校园 provider 是 `manual`。默认配置不包含学校账号、密码或集群中转。

## 4. 仅在需要时认证

先检查通道：

```bash
scholar-fetch status --json
```

如果结果是 `login_required`，可先检测校园门户：

```bash
scholar-fetch campus detect --json
```

检测在下载沙箱内进行，不发送凭据或 Cookie，不读取响应体，也不返回查询字符串。同主机重定向最多跟随 3 跳；跨主机目标会以 `redirect_not_followed: true` 返回，不会继续跟随，也不会关闭证书校验。如果 TLS 拦截表明需要认证，结果包含 `auth_required: true` 并以状态码 3 退出。检测默认使用 `--no-login`；只有显式添加 `--allow-login` 才允许调用已配置的 provider。

然后在普通浏览器中完成手动认证：

```bash
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

请将示例 URL 替换为所在校园的门户。密码、验证码、MFA 和扫码步骤都留在浏览器中。

自动 provider 为可选功能。使用前检查凭据后端：

```bash
python -m pip install -e '.[auth]'
scholar-fetch campus use fudan
scholar-fetch auth setup --check --json
scholar-fetch auth setup
scholar-fetch auth login --provider fudan
```

`auto` 后端优先使用 Python keyring，其次使用 `secret-tool`；不会静默回退到明文文件。`auth setup --check` 不读取已保存的凭据；后端不可用时以状态码 3 退出并打印安装提示。`auth status --json`、`auth inspect --json` 和 `doctor --service auth --json` 也不会读取已保存的密码；`doctor --service auth` 检查 provider 依赖和凭据后端可用性，不检查密码是否有效。

更多自动 provider 和安全存储说明见 [校园认证](CAMPUS.md) 与 [凭据管理](CREDENTIALS.md)。

## 5. 从 Hugging Face 下载

预览数据集选择，不写目标目录：

```bash
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --dry-run --json
```

固定 commit 下载单个文件，并校验外部 SHA-256：

```bash
scholar-fetch hf download ylecun/mnist mnist/test-00000-of-00001.parquet \
  --repo-type dataset \
  --revision 77f3279092a1c1579b2250db8eafed0ad422088c \
  --sha256 d49fcf556ce25b002b302e318ce4a11098bbfe5d4499c3f35d7c72297c52374b \
  --local-dir ./data
```

下载多个模型文件：

```bash
scholar-fetch hf download Qwen/Qwen2.5-0.5B-Instruct \
  config.json tokenizer_config.json --local-dir ./qwen --json
```

按需使用 `--repo-type model|dataset|space`。省略文件和筛选条件会选择整个仓库。托管 HF runtime 会自动创建并校验，详见 [HF runtime](RUNTIME.md)。

## 6. 从 Google Cloud Storage 下载

下载单个公开对象：

```bash
scholar-fetch gcs download \
  gs://gcp-public-data--gnomad/intervals/exomes_high_coverage.auto.interval_list \
  --local-dir ./data
```

下载前预览前缀：

```bash
scholar-fetch gcs download gs://gcp-public-data--gnomad/intervals/ \
  --recursive --include 'exomes_high_coverage.*' --dry-run --json
```

审核文件列表后移除 `--dry-run`。目录下载必须显式使用 `--recursive`。单个对象可用 `--generation` 固定版本，CRC32C 会自动校验。也接受无签名的 `https://storage.googleapis.com/bucket/object` URL。详见 [GCS 下载](GCS.md)。

## 7. 查询元数据

以下命令不创建输出目录：

```bash
scholar-fetch hf info ylecun/mnist --repo-type dataset --json
scholar-fetch gcs ls gs://cloud-samples-data/storage/static-hosting/ --recursive --json
scholar-fetch gcs stat gs://cloud-samples-data/storage/static-hosting/index.html --json
```

## 8. 保存计划并执行

先保存已审核的预览，之后执行固定版本的计划：

```bash
scholar-fetch hf plan ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data/mnist \
  --output ./mnist-plan.json
scholar-fetch apply ./mnist-plan.json
```

`apply` 不会再次请求预览：HF 分支会替换为计划批准的 commit，递归 GCS 列表必须与批准的对象版本一致。

校验或执行串行批处理文件：

```bash
scholar-fetch batch ./jobs.json --validate --json
scholar-fetch batch ./jobs.json --dry-run --json
scholar-fetch batch ./jobs.json --apply --json
```

`--validate` 只做离线校验，不创建通道、不联网、不读取凭据，也不会创建输出目录。文件格式、版本固定和失败规则见 [下载计划与批处理](PLANS_ZH.md)。

## 9. 校验、重试和原子发布

每次成功下载都会写入本地清单。可完全离线复验：

```bash
scholar-fetch verify ./data/.scholar-fetch/*/manifest.json
```

下载中断后，使用相同来源、筛选条件和目标目录重跑原命令；工具会尽可能复用暂存数据。需要发布失败时回滚本任务创建的文件，可添加 `--atomic`：

```bash
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data --atomic
```

不要删除发布 journal 来绕过恢复。

## 10. 查看和清理本地状态

```bash
scholar-fetch cache info --json
scholar-fetch cache prune --older-than-days 30 --json
scholar-fetch jobs list --root ./data --json
scholar-fetch jobs clean --root ./data --json
```

清理命令默认都是 dry-run，只有添加 `--apply` 才会实际删除。它们不会选择清单或已发布的数据文件。详见 [缓存与任务状态](STATE_ZH.md)。

终端下载显示进度、传输速度和 ETA。使用 `--quiet` 关闭进度，或使用 `--verbose` 获取更多诊断；`--json` 始终保证 stdout 是机器可读格式。

## 故障排查

- `login_required`：完成校园认证后重试。
- 缺少 Bubblewrap、nftables、slirp4netns、seccomp 或用户命名空间：查看 [安装与支持平台](INSTALL.md) 并运行 `scholar-fetch doctor`。
- HF runtime 错误：运行 `scholar-fetch runtime doctor`；只有托管 runtime 损坏时才使用 `runtime repair`。
- 不支持的 URL 或来源：查看 [支持的数据源](SUPPORTED_SOURCES.md)。目前不支持任意 HTTPS、S3、Azure 或 ModelScope URL。
- 通道或 TLS 错误：运行 `scholar-fetch --debug doctor --service hf|gcs --json`，然后查看 [故障排查](DEBUG.md)。

下载的仓库文件不会被执行。仅支持匿名公开 HF/GCS 资源；私有仓库、签名 URL、Google 账号和 Requester Pays bucket 不在支持范围内。
