# HF runtime

`scholar_fetch.runtime` 为 Hugging Face 适配器管理独立、可复现的 Python
runtime。它不依赖 scholar-fetch 自身所在的 Python 环境，也不会修改宿主
Python、代理、hosts 或证书配置。

## 选择规则

调用方向 `ensure_hf_runtime(config)` 传入配置后：

1. 如果 `config["hf_prefix"]` 是非空路径，直接验证该 prefix 并返回。
   prefix 必须包含可执行的 `bin/python3`，并且 `huggingface_hub` 及锁文件
   中适用于当前平台/Python 版本的传递依赖版本都必须与锁文件一致。
2. 如果 `hf_prefix` 为 `null` 或不存在，则使用托管 runtime：

   ```text
   <cache_dir>/runtimes/hf/<requirements-hf.lock 的 SHA-256>/venv
   ```

   默认 `<cache_dir>` 是 `$XDG_CACHE_HOME/scholar-fetch`，未设置
   `XDG_CACHE_HOME` 时为 `~/.cache/scholar-fetch`。

锁文件的完整字节内容参与摘要计算。更新锁文件会选择新的缓存目录，不会
覆盖旧 runtime；确认没有进程使用旧目录后可以手动删除它。

## 命令与 Python API

CLI 集成入口：

```bash
# 只检查，不创建或修复
scholar-fetch runtime doctor --json

# 按需创建并验证
scholar-fetch runtime ensure --json

# 删除损坏的托管 runtime 并按锁文件重建
scholar-fetch runtime repair --json
```

等价的 Python API：

```python
from scholar_fetch.config import load_config
from scholar_fetch.runtime import (
    ensure_hf_runtime,
    hf_runtime_status,
    repair_hf_runtime,
)

config = load_config()
print(hf_runtime_status(config))
prefix = ensure_hf_runtime(config)
print(prefix)
# 仅在确认托管 runtime 损坏时执行：
# prefix = repair_hf_runtime(config)
```

`ensure_hf_runtime()` 在缓存命中时只运行隔离导入校验，不调用 uv 或 pip。
`hf_runtime_status()` 不写缓存，并返回以下状态之一：

- `ready`：prefix 和所有适用依赖均通过校验；
- `missing`：托管 runtime 尚不存在；
- `broken`：prefix、marker、导入或依赖校验失败。

状态结果包含 `prefix`、`managed`、`lock_sha256`、
`huggingface_hub`， ready 时还包含 `installed_huggingface_hub` 和
`python_version`。`ensure_hf_runtime()` 与 `repair_hf_runtime()` 遇到超时、
缺少依赖、marker 摘要不符或版本不符时抛出 `ConfigError`；CLI 会将其映射为
`config_error`。

显式 `hf_prefix` 是用户托管的覆盖选项。`repair_hf_runtime()` 对显式
prefix 只重新验证，不删除或修改它；需要修复时应由用户修复该 Python 环境，
或清除 `hf_prefix` 以改用托管 runtime。

## 创建、复用与修复

托管 runtime 的创建过程：

1. 优先选择系统 `/usr/bin/python3`（避免 conda 的 OpenSSL ABI 与系统库冲突），
   使用 `uv venv` 创建环境，再用 `uv pip install --require-hashes`
   安装 `src/scholar_fetch/data/requirements-hf.lock`。
2. 如果 uv 不可用，或创建、安装、导入校验任一步失败，则删除半成品并回退到
   系统 Python 的 `-m venv` 加 `python -m pip install --require-hashes`。
3. 安装后使用目标 prefix 的 `bin/python3 -I` 导入 `huggingface_hub`，通过
   `importlib.metadata` 检查所有适用依赖版本。
4. 校验成功后原子写入 marker：

   ```text
   venv/.scholar-fetch-hf-runtime.json
   ```

   marker 记录锁文件 SHA-256、`huggingface_hub` 版本、安装器和 Python 版本。

已有 runtime 如果 marker 和导入校验均成功就直接复用。没有 marker 的已有
环境只有通过完整版本校验后才会被采纳并补写 marker。marker 损坏、摘要不符、
版本不符或导入失败时，`ensure_hf_runtime()` 会报错，应运行 repair 或删除对应
缓存目录。

创建和修复使用文件锁串行化。安装命令保留显式配置的 PyPI 镜像和代理变量，
但始终强制锁文件哈希，不传递 HF Token 或校园凭据。导入校验超时使用
`http_timeout`，安装超时至少为 300 秒。沙箱只挂载托管 runtime 的
site-packages，并通过 `/hf_bootstrap.py` 注入导入路径。

## 锁文件更新流程

锁文件固定 `huggingface_hub==1.31.0` 及其完整传递依赖，包含每个分发的
SHA-256。它由 uv 生成，使用 universal resolution，目标 Python 为 3.10，因此
同一文件覆盖 Python 3.10、3.11 和 3.12；`filelock` 等按 Python 版本分支的
依赖保留 marker。

更新时先修改 `src/scholar_fetch/data/requirements-hf.in` 中的版本，然后重新生成，
不要手工编辑摘要：

```bash
uv pip compile \
  --universal \
  --python-version 3.10 \
  --generate-hashes \
  --custom-compile-command 'uv pip compile --universal --python-version 3.10 --generate-hashes requirements-hf.in' \
  src/scholar_fetch/data/requirements-hf.in \
  --output-file src/scholar_fetch/data/requirements-hf.lock
```

将生成日期、uv 版本和输入版本写入锁文件头部注释，然后运行：

```bash
python3 -m pytest tests/test_runtime.py
ruff check src tests
python3 -m mypy
```

测试全部 mock subprocess、venv 和导入校验，不访问网络。发布包时必须把
`requirements-hf.lock` 作为 `scholar_fetch` 的 package data 一并分发。
