# scholar-fetch agent guide

`scholar-fetch` 通过 ScholarTool 沙箱下载公开 HF/GCS 数据。校园认证与学校解耦：默认 `manual`，少数学校提供自动 provider。

1. 先用 `scholar-fetch hf download --help` 或 `scholar-fetch gcs download --help` 查看参数。预检使用 `--dry-run --json`；默认不登录，不要主动加 `--allow-login`。
2. 不传 Token、签名 URL、Cookie、校园账号、密码或代理。需要认证时优先让用户执行 `scholar-fetch auth login`。
3. HF 用 `--revision` 固定提交；GCS 单对象用 `--generation` 固定版本。单文件有外部摘要时加 `--sha256`。GCS 目录下载必须显式 `--recursive`。
4. 检查 `files`、`manifest` 和提交号或每个对象的 generation。复验使用 `scholar-fetch verify <manifest>`。
5. 出错先运行 `scholar-fetch --debug doctor --service hf|gcs --json`，再看 `docs/DEBUG.md`。不要把凭据、页面内容或签名链接贴进日志。
6. 不在宿主直接运行 ScholarTool，不修改全局代理、hosts、证书库或 SSH 配置。
7. 离线测试使用 `python3 -m pytest`。需要网络的集成测试必须显式启用，且不能使用真实校园凭据。
8. 新增学校时实现 `campus` provider，不要改 ScholarTool/HF/GCS 核心；可通过 `scholar_fetch.providers` entry point 注册。
9. 新增下载源实现 `adapters.AdapterSpec` 和沙箱 adapter 模块，通过 `scholar_fetch.adapters` entry point 注册，不要修改 CLI/沙箱分发。
10. HF 默认使用 `runtime` 管理的锁定环境；不要绕过锁文件改用宿主任意环境。凭据使用 keyring/secret-tool，禁止静默明文回退。
11. 多文件发布需要事务语义时使用 `--atomic`，不要删除 journal 或绕过恢复逻辑。
