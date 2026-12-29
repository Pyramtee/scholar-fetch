# 下载 Google Cloud Storage 公开对象

执行 `scholar-fetch gcs download`。支持 `gs://bucket/object` 和无签名的 `https://storage.googleapis.com/bucket/object`，均经 ScholarTool 沙箱访问 Google 官方的 `www.googleapis.com` JSON API。仅匿名读取，不调用 gcloud，不加载 Google 账号、服务账号、代理或计费项目。校园认证与 Google 数据访问权限相互独立。

## 单个对象

```bash
uri='gs://gcp-public-data--gnomad/intervals/exomes_high_coverage.auto.interval_list'
scholar-fetch gcs download "$uri" --dry-run --json
scholar-fetch gcs download "$uri" --local-dir ./data \
  --generation 1600792576698557 \
  --sha256 b6d071fbc5f33f910004fe1538ff82f844eabec72490e75048867960c0a9e894
```

示例输出到 `./data/exomes_high_coverage.auto.interval_list`。摘要来自对同一公开文件的另一次直连下载。省略 `--local-dir` 时默认目录为 `./<bucket>`。`--dry-run` 只读取元数据，返回 `files[].generation`、`size`、`crc32c`。版本号按字符串处理，避免长整数失真。省略 `--generation` 时先查询当前版本，再锁定该版本传输。

`gs://` 后面的对象名按原文处理，HTTPS 地址中的百分号编码会解码一次。路径含空格时用引号。不要传含查询参数、签名或片段的地址。

## 按目录筛选

```bash
scholar-fetch gcs download 'gs://gcp-public-data--gnomad/intervals/' \
  --recursive --include 'exomes_high_coverage.*' --exclude '*.tmp' \
  --max-workers 2 --local-dir ./intervals --dry-run --json
```

确认清单后去掉 `--dry-run`。前缀须以 `/` 结尾。`--include`、`--exclude` 可重复，匹配前缀以下的相对路径，`*` 可跨目录。文件按相对路径写入，先包含后排除。列举目录需要 bucket 允许匿名 list，单个对象只需匿名 get。`--recursive` 直接作用于 bucket 根时会列举整个 bucket。多个对象各自固定版本，默认最多四个文件并发；大对象可通过 `--connections auto|1..16` 使用多连接 Range 下载，详见[多连接下载](MULTI_CONNECTION_ZH.md)。

## 重试、校验与诊断

- 中断后保持来源、筛选和输出目录不变，重跑原命令。临时分片按对象名及版本区分，使用 Range 请求剩余字节。服务器忽略 Range 时从头下载。版本改变时不会拼接旧数据。固定版本的单文件有完整本地清单时会复验并复用。
- 文件按存储字节保存，检查长度与 Google CRC32C，再记录本地 SHA-256。仅单文件可以指定 `--sha256`。同名不同内容不会覆盖。`scholar-fetch verify <清单路径>` 可离线复验。
- `--json` 中 `download_bytes` 是本次成功传输的新字节数，`transfer_seconds` 包括数据请求、写盘和 CRC32C 校验，不含初始化、获取清单和发布时的本地 SHA-256。续传时计入复核已有分片的耗时。`--debug` 输出目标域名和暂存路径。
- `scholar-fetch --debug doctor --service gcs` 检查沙箱和握手。`--no-login` 禁止自动提交校园凭据。HTTP 401/403 常见于不允许匿名访问的对象或前缀。本工具不支持 Requester Pays 计费、受限数据或 Google Drive 分享链接。详见 [DEBUG.md](DEBUG.md)。

官方参考有 [请求端点](https://docs.cloud.google.com/storage/docs/request-endpoints)、[获取对象](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/get)、[列举对象](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/list) 和 [数据校验](https://docs.cloud.google.com/storage/docs/data-validation)。
