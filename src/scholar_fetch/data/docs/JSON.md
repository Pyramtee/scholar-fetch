# JSON 输出约定

`--json` 将结果写到标准输出，诊断信息写到标准错误。程序退出后应只解析一个 JSON 值。

## 结果

命令结果尽量包含：

```json
{
  "schema_version": 1,
  "app_version": "0.2.0",
  "profile_version": "2.0.0",
  "service": "hf",
  "provider": "manual",
  "status": "ready"
}
```

下载结果额外包含 `files`、`commit` 或 `generation`、`manifest`，以及可选的 `reused`、`download_bytes`、`transfer_seconds` 和 `atomic`。多连接下载还会返回 `range_count`、`connections_used`、`resumed_bytes` 和 `retries`；dry-run 可包含 `range_plans`。外部 Adapter 使用通用来源字段与文件摘要，不要求 HF/GCS 专属字段。

## 错误

```json
{
  "schema_version": 1,
  "error": "ConfigError",
  "code": "config_error",
  "detail": "..."
}
```

常见 `code`：

- `usage_error`：参数错误，退出码 2；
- `config_error`：配置或 profile 无效；
- `auth_required`：需要校园认证，退出码 3；
- `auth_state`：provider 认证失败或超时；
- `checksum_mismatch`：摘要不一致；
- `output_conflict`：目标文件内容冲突；
- `runtime_error`：其他运行错误。

退出码约定：`0` 成功，`1` 配置/运行/校验失败，`2` 参数错误，`3` 需要认证或诊断未就绪，`130` 用户中断。

## Manifest

每个下载任务在 `<output>/.scholar-fetch/<task-id>/manifest.json` 写入清单，包含：

- `schema_version`、`app_version`；
- 来源与任务选择条件；
- HF `commit` 或 GCS 对象 `generation`；
- 每个文件的相对路径、大小和 SHA-256；
- HF Git blob/LFS 摘要或 GCS CRC32C；
- 传输统计。

`scholar-fetch verify <manifest.json>` 完全离线，按 schema 校验清单并重新计算文件摘要。

## Provider 状态

- `ready`：通道可用；
- `login_required`：需要校园认证；
- `unsupported`：当前 provider 不认识该入口；
- `failed`：检查或认证失败。
