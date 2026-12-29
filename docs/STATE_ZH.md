# 缓存与任务状态

`scholar_fetch.state` 提供只读统计和保守清理。统计只读取目录元数据和文件大小，不读取包内容或凭据，也不调用下载器或 runtime。

## 输出目录

调用 `jobs_list(root)` 和 `jobs_clean(root)` 时必须显式传入输出目录。`cache_info(config)` 和 `cache_prune(config, ...)` 则通过配置中的 `output_dirs` 或 `output_dir` 选择目录；默认是当前工作目录。

```json
{
  "output_dirs": ["/data/hf-repo", "/data/gcs-bucket"]
}
```

多连接下载中断后，任务的 `partial/.cache/ranges/` 中可能保留 Range 控制文件和分片。清理逻辑会保留非空 partial，也不会把这些文件当作已发布数据。

每个输出目录在以下位置保存任务元数据：

```text
<output>/.scholar-fetch/<task-id>/
├── manifest.json
├── publish-journal.json   # 可选的恢复 journal
└── partial/               # 可选的暂存目录
```

## 查看缓存

```bash
scholar-fetch cache info --json
scholar-fetch cache prune --json
scholar-fetch cache prune --older-than-days 30 --apply --json
```

`cache_info()` 报告：

- `package_cache`：HF runtime 之外的大小和普通文件数量，并单独统计可重建的临时文件；
- `hf_runtime`：所有托管 runtime 版本、当前锁文件版本、大小和文件数量；
- `outputs`：每个已配置输出目录的元数据大小和文件数量；
- `total_bytes`、`total_files` 和 `total_symlinks`：上述范围的总计。

符号链接只计数，不会被跟随。已发布的数据文件不计入 `.scholar-fetch` 元数据总量。

## 安全清理缓存

```python
from scholar_fetch.state import cache_prune

plan = cache_prune(config)                         # 默认 dry-run
plan = cache_prune(config, older_than_days=30)     # 包含旧的 partial
result = cache_prune(config, dry_run=False)        # 实际删除
```

CLI 将 `--apply` 映射为 `dry_run=False`。Python API 默认从不删除文件。

只有以下路径符合清理条件：

1. 匹配 `tempfile` 命名规则的普通包缓存临时文件；
2. 锁文件哈希不是当前锁文件的托管 HF runtime 目录；
3. 没有 journal 的任务 `partial` 目录，且必须显式提供 `--older-than-days`。

`older_than_days` 必须是非负有限数值。partial 的年龄按目录 mtime 计算。清单、journal 和已发布输出文件永远不会被选中。带 journal 的任务所属 partial 始终保留。

结果包含 `dry_run`、`older_than_days`、`candidates`、`would_remove`、`removed`、`bytes` 和 `files`。dry-run 时 `removed` 为空，候选出现在 `would_remove` 中。

## 列出和清理任务

```bash
scholar-fetch jobs list --root ./data --json
scholar-fetch jobs clean --root ./data --json
scholar-fetch jobs clean --root ./data --apply --json
```

`jobs_list(root)` 扫描 `<root>/.scholar-fetch/*/manifest.json`，按任务 ID 排序返回结果。每项包含：

- `task`、`root` 和 `source`；
- HF 的 `revision`/`commit` 或 GCS 的 `generation`；
- `files`/`file_count` 和 `bytes`/`total_bytes`；
- `manifest`/`manifest_path`、`mtime` 和 `mtime_ns`；
- `has_journal` 和 `has_partial`。

数量和大小来自清单；不会读取已发布文件。无效 JSON 和指向符号链接的清单路径会被拒绝。

`jobs_clean(root)` 只处理有清单的任务。删除前会执行完整清单校验，包括每个已发布文件的大小和 SHA-256。它只可能删除：

- 已完成任务所属的空 `partial` 目录；
- 状态为 `complete`、`manifest` 或 `committed`，且 `manifest_data` 与已校验清单完全一致的 journal。

只有当前清单证明事务已越过提交点时，journal 才被视为过期；不使用墙上时钟年龄。非空 partial、活动 journal、无效清单和不匹配的 journal 都会保留；不安全或不一致的 journal 会导致错误。

## 删除安全

每条删除路径都会检查符号链接组件，并使用 `private`（当前用户所有的 `0700` 目录）或 `regular`（普通文件）进行校验。候选目录树会先扫描，若包含符号链接或特殊文件则拒绝。dry-run 执行相同的安全检查，但不修改文件系统。实际删除前还会重新验证 journal，避免任务在规划期间变为活动状态。
