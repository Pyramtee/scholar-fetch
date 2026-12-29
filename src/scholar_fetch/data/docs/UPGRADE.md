# 版本更新和回退

项目版本、ScholarTool profile 版本和上游 ScholarTool 二进制版本是三个独立概念。

```bash
scholar-fetch --version
scholar-fetch tool version
scholar-fetch config show
```

## 更新 ScholarTool profile

1. 复制当前 profile 到候选文件；
2. 更新包地址和核实过的 SHA-256；
3. 用同一候选 profile 检查：

```bash
scholar-fetch --profile ./candidate.json tool version
scholar-fetch --profile ./candidate.json tool help
scholar-fetch --profile ./candidate.json tool test
scholar-fetch --profile ./candidate.json --debug tool inspect
scholar-fetch --profile ./candidate.json --debug doctor --service hf
scholar-fetch --profile ./candidate.json --debug doctor --service gcs
```

4. 核对 `activation`、`ca_file`、`domains`、`gcs_endpoint`、`doh_ips`、`gateway_networks` 和 CA DER SHA-256；
5. 确认后把用户配置中的 `active_profile` 指向新 profile。

`tool check` 只比较配置中 ScholarTool 包的远端 SHA-256，不自动更新活动 profile。固定摘要便于复现，但不能替代发布方签名。

## 更新应用

```bash
python3 -m pip install --upgrade scholar-fetch
scholar-fetch --version
```

回退时安装旧版本，并保留旧 profile 和缓存。不要删除 `~/.cache/scholar-fetch`，除非明确要重新下载所有依赖。

## 更新 HF Runtime

锁文件变化会自动选择新的缓存目录，旧 runtime 保留以便回退：

```bash
scholar-fetch runtime doctor
scholar-fetch runtime ensure
scholar-fetch runtime repair
```

显式 `hf_prefix` 必须满足当前锁文件，否则 `doctor` 会报告版本不符。

## 更新校园 provider

provider 与项目版本一起发布。自动登录 provider 的页面选择器、端点或表单变化时，应回退到 `manual`：

```bash
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

## 最小回归

```bash
python3 -m pytest
scholar-fetch config validate
scholar-fetch doctor
scholar-fetch hf download ylecun/mnist --type dataset --dry-run --no-login --json
scholar-fetch gcs download gs://gcp-public-data--gnomad/intervals/ \
  --recursive --include 'exomes_high_coverage.*' --dry-run --no-login --json
```

需要真实传输时，使用固定的 commit/generation 和外部 SHA-256，并在临时目录中验证 `scholar-fetch verify`。
