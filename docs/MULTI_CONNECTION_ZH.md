# 多连接下载

[English](MULTI_CONNECTION.md)

`scholar-fetch` 为 **Hugging Face LFS 对象**和 **Google Cloud Storage 对象**提供
aria2 风格的字节 Range 下载。大文件可以通过多个连接传输；普通 HF Git blob 仍使用现有的单连接路径。

## 参数

以下参数适用于 `hf download`、`hf plan`、`gcs download` 和 `gcs plan`，也可用于批处理任务：

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `--connections auto\|1..16` | `auto` | 每个文件的 Range 连接数。`auto` 根据文件大小选择，最多 16；整数表示请求该数量以内的连接。 |
| `--min-split-size BYTES` | `8388608`（8 MiB） | 启用拆分的最小文件大小和规划粒度；小于该值的文件使用单连接。 |
| `--range-retries N` | `3` | 每个 Range 在首次尝试后的重试次数，接受 `0..10`。 |

`--connections` 按文件计算；`--max-workers` 控制同时传输的文件数，因此总请求数可能是两者的乘积。在受限或限速链路上应降低这两个值。Range 按 1 MiB 对齐，因此文件大小不均匀时，实际 `range_count` 可能小于请求的连接数。

## 适用范围与回退

- HF 多连接下载适用于 LFS 对象，不适用于普通 Git blob。
- GCS 多连接下载适用于单个对象，包括递归前缀下载中选中的对象。
- `--connections 1`、小于 `--min-split-size` 的文件以及不支持的文件类型使用单连接。
- 如果服务器忽略 `Range` 并以 `200` 返回完整对象，下载器会回退到单连接，并丢弃不兼容的部分数据。部分响应元数据非法时会安全失败，不会拼接数据。
- 所有 Range 都遵守固定 HF commit 和 GCS generation。

## 示例

```bash
# Hugging Face LFS 对象
scholar-fetch hf download org/repo weights.safetensors \
  --repo-type model --revision main --connections 16 \
  --min-split-size 8388608 --range-retries 3 --local-dir ./data

# GCS 对象；固定 generation 以保证可复现传输
scholar-fetch gcs download gs://bucket/large-object.bin \
  --generation 123456789 --connections auto --local-dir ./data
```

需要可复现的 HF 下载时，请使用 `--revision <40字符commit号>`。

## Dry-run Range 计划

传输前先审核拆分方案：

```bash
scholar-fetch hf download org/repo weights.safetensors \
  --connections 8 --dry-run --json
scholar-fetch gcs download gs://bucket/large-object.bin \
  --connections 8 --dry-run --json
```

JSON 预览包含每个文件的 Range 规划元数据，包括适用文件的计划连接数和字节范围。Dry-run 只读取源端元数据，不创建目标目录、分片文件或 Range 控制文件。

## 续传、控制文件与完整性

多连接下载中断后，Range 控制文件和分片数据会保留在任务暂存目录的 `.cache/ranges/` 树中。控制数据记录计划范围和已完成字节，并以源对象及其固定 commit 或 generation 为键。使用同一命令和同一目标目录重跑即可续传；对象版本改变后不会复用旧字节。如果更改 `--connections` 等 Range 参数，当前传输完成前会继续沿用已保存的范围布局。

控制文件属于内部状态，不是发布数据。不要编辑或删除它们来强制复用。验证成功后会删除控制文件；损坏或超大的分片会被安全丢弃。分片和组装文件同时存在时，多连接传输最多可能需要约两倍对象大小的临时空闲磁盘空间。

组装完成后，下载器会在发布前检查预期大小和完整性：

- HF LFS：仓库中的 SHA-256；
- GCS：CRC32C 和 generation；
- 调用方提供的外部 `--sha256`；
- 普通 HF Git blob 仍执行 Git blob SHA-1 校验。

校验不通过时下载失败，不会发布未验证内容。常规清单和
`scholar-fetch verify` 流程仍然适用。

## 计划与批处理

`hf plan` 和 `gcs plan` 接受相同的 Range 参数。已批准的计划会保存设置和 dry-run 预览；`apply` 使用保存的版本固定信息执行计划。

```bash
scholar-fetch hf plan org/repo weights.safetensors \
  --connections 8 --min-split-size 8388608 --range-retries 3 \
  --local-dir ./data --output ./hf-plan.json
scholar-fetch apply ./hf-plan.json

scholar-fetch gcs plan gs://bucket/large-object.bin \
  --connections auto --local-dir ./data --output ./gcs-plan.json
scholar-fetch apply ./gcs-plan.json
```

批处理任务使用对应的 argparse 字段名：

```json
{
  "jobs": [
    {
      "name": "weights",
      "adapter": "hf",
      "args": {
        "repo": "org/repo",
        "files": ["weights.safetensors"],
        "revision": "main",
        "connections": 8,
        "min_split_size": 8388608,
        "range_retries": 3
      },
      "dest": "./data"
    }
  ]
}
```

`connections` 接受 `"auto"`、整数 `0`（JSON 中表示 auto）或 1 到 16 的整数。使用 `batch --validate` 离线校验参数，`batch --dry-run` 获取元数据并查看计划，`batch --apply` 执行传输。完整格式和安全规则见[下载计划与批处理](PLANS_ZH.md)。

## 实测基准

单个大文件的代表性吞吐量如下：

| 连接数 | 吞吐量（MB/s） |
| ---: | ---: |
| 1 | ~10.5–11.5 |
| 2 | ~18.1 |
| 4 | ~21.1 |
| 8 | ~26.7 |
| 16 | ~29.1–30.4 |
| 32 | ~22.4 |

**本次测量中 16 个连接最快。** 32 连接一行是超出支持范围的实验，CLI 最多支持 16。由于 1 MiB 对齐、本地组装和最终完整性校验，端到端吞吐量可能更低。这些数字不构成吞吐量保证；源站、网络、存储、文件大小和其他流量都会影响结果。
