# 安装与支持平台

## 支持范围

`scholar-fetch` 的沙箱层面向 Linux。优先支持：

- Ubuntu 22.04 / 24.04；
- Debian 12 / 13；
- x86_64 与 arm64；
- Python 3.10–3.12。

ScholarTool 本身支持更多系统，但 scholar-fetch 的 Bubblewrap/seccomp 沙箱需要单独验证。`doctor` 会报告当前平台是否满足要求。

## 系统依赖

Debian/Ubuntu 示例：

```bash
sudo apt install bubblewrap nftables slirp4netns libseccomp2 \
  ca-certificates curl openssl dpkg
```

还需要允许非特权用户命名空间。若 `doctor` 报 `no netns`，请检查内核和发行版的 user namespace 设置。

## Python 安装

```bash
python3 -m pip install -e '.[dev,hf]'
```

只使用核心 CLI 时可以省略 `hf` extra；HF 默认由 `runtime` 创建带锁文件的独立环境。显式设置 `hf_prefix` 时会按同一锁文件校验。GCS 适配器优先使用系统 `/usr/bin/python3`，避免 conda Python 的 `_ssl` 与系统 OpenSSL 版本不一致。

自动校园 provider 建议安装 `auth` extra 使用 Python keyring；没有 keyring 时可使用系统 `secret-tool`。

## 配置

```bash
scholar-fetch config init
scholar-fetch config show
scholar-fetch doctor
```

配置搜索顺序：

1. `--site /path/to/site.json`；
2. `SCHOLAR_FETCH_SITE`；
3. `$XDG_CONFIG_HOME/scholar-fetch/site.json`；
4. `~/.config/scholar-fetch/site.json`；
5. 内置默认值。

默认配置：

- 不使用任何集群中转主机；
- 校园 provider 为 `manual`；
- 不包含学校 IP、账号或密码；
- 包缓存位于 `$XDG_CACHE_HOME/scholar-fetch`。

## 验证

```bash
scholar-fetch --version
scholar-fetch doctor
scholar-fetch runtime doctor
scholar-fetch status --json
scholar-fetch hf download ylecun/mnist --type dataset --dry-run --json
```

`status` 返回 `login_required` 不是错误，只表示当前校园出口需要认证。执行 `scholar-fetch auth login` 即可。
