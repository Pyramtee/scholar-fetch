# 下载计划与批处理

计划文件记录已审核的 dry-run 预览。`apply` 执行计划时不会再次请求预览：HF 分支会替换为已批准的 commit，递归 GCS 列表必须与已批准的对象版本一致。批处理按依赖顺序串行运行多个任务。两者都使用常规 ScholarTool 沙箱，不会在宿主上直接运行 ScholarTool。

## 创建并应用计划

```bash
scholar-fetch hf plan ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --local-dir ./data/mnist \
  --output ./mnist-plan.json

scholar-fetch apply ./mnist-plan.json
```

对应的 GCS 命令：

```bash
scholar-fetch gcs plan gs://bucket/prefix/ --recursive \
  --local-dir ./data/bucket --output ./gcs-plan.json
scholar-fetch apply ./gcs-plan.json
```

计划文件使用 schema version 1：

```json
{
  "schema_version": 1,
  "app_version": "0.2.0",
  "adapter": "hf",
  "job": {
    "source": "hf",
    "repo": "org/repo",
    "revision": "main",
    "dry_run": true
  },
  "preview": {
    "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "files": [
      {"path": "data.bin", "size": 3, "git_blob": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
    ]
  },
  "dest": "/absolute/path/to/output"
}
```

目标目录依次从 `job.dest`、`job.local_dir`、`job.output`、`preview.dest`、`preview.local_dir`、`preview.output` 或 adapter 默认值中选择。CLI 会把最终的 `--local-dir` 选择写入计划；相对目标目录会保存为绝对路径。

`load_plan()` 离线校验 schema、应用版本、adapter、任务约束、预览文件、版本固定信息和目标目录。它会拒绝重复 JSON 字段、非标准数值、符号链接、重复或冲突路径、路径穿越、文件系统根目录和保留的元数据路径。

### 版本固定

应用计划时：

- 将 `dry_run` 设为 `false`；
- 将 HF 分支或标签替换为已批准的 40 字符 commit；
- 将单个 GCS 对象固定到已批准的 generation；
- 对递归 GCS 计划，在传输任何字节前，将当前前缀列表与每个已批准路径的大小、generation 和 CRC32C 比较。

如果列表发生变化或不完整，命令会失败，不会静默下载另一组对象。传输期间仍会执行常规 adapter 完整性校验。

Python API 支持注入 channel factory：

```python
from scholar_fetch.plan import apply_plan, load_plan

plan = load_plan("download-plan.json")
result = apply_plan(plan, channel_factory, config)
```

标准 factory 签名为 `channel_factory(adapter_name, config)`，必须返回已激活且已授权的 `Channel`；也接受单参数闭包。应用计划不会再次发起预览请求。

下载和计划应用默认不调用校园登录 provider。请先完成认证，或显式为 `apply`（以及批处理中单个任务的 `args`）添加 `--allow-login`。`credential_store` 可在顶层或 `campus` 中持久化为 `auto`、`keyring`、`secret-tool`、`file` 或 `none`；`auto` 不会回退到明文文件。

## 批处理文件

`batch` 接受包含 `jobs` 数组的 JSON 对象：

```json
{
  "jobs": [
    {
      "name": "base",
      "adapter": "hf",
      "args": {"repo": "org/repo", "revision": "main"},
      "dest": "./data/base"
    },
    {
      "name": "derived",
      "adapter": "hf",
      "args": {"repo": "org/other", "revision": "main"},
      "dest": "./data/derived",
      "depends_on": ["base"]
    }
  ]
}
```

每个 `args` 对象包含与对应 argparse namespace 相同的字段，例如 `repo`、`files`、`revision`、`recursive`、`include`、`allow_login`、`atomic`、`connections`、`min_split_size` 或 `range_retries`。`dest` 是该任务的输出目录。Range 规划和续传语义见[多连接下载](MULTI_CONNECTION_ZH.md)。

```bash
scholar-fetch batch ./jobs.json --validate --json
scholar-fetch batch ./jobs.json --dry-run --json
scholar-fetch batch ./jobs.json --apply --json
```

`--validate` 只做离线校验：检查依赖、adapter 参数和目标目录，不创建通道、不联网、不读取凭据，也不会创建输出目录。`--validate`、`--dry-run` 和 `--apply` 互斥。

批处理执行规则：

- 任务按稳定的拓扑顺序串行运行；
- 执行前拒绝重复名称、缺失依赖、自依赖和循环依赖；
- 默认为 dry-run；`--apply` 才执行传输；
- dry-run 不会调用校园登录 provider，即使任务 `args` 中包含 `allow_login: true`；
- 第一个异常或失败结果会停止批处理；
- 所有剩余任务报告为 `skipped`；
- 任一任务失败时命令以非零状态退出；
- 每个任务使用常规目标目录检查、清单、重试行为和可选的 `--atomic` 发布语义。

Python API 为 `load_jobs(path)` 加 `run_batch(jobs, runner, dry_run=True)`。runner 接收任务和 `dry_run` 关键字参数，并负责 adapter、channel 和认证集成。
