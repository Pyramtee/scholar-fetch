# 校园认证模型

ScholarTool 负责网络通道，校园门户认证是独立一层。`scholar-fetch` 不绑定任何学校：所有校园默认使用 `manual` provider，少数学校可以提供自动登录 provider。

## 手动认证

```bash
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

流程：

1. 激活 ScholarTool；
2. 检查下载通道 TLS；
3. 需要认证时打开或打印门户 URL；
4. 用户在普通浏览器中完成认证；
5. 工具轮询通道，恢复后继续下载。

手动认证不读取、不保存、不提交校园密码，天然支持验证码、MFA、扫码和二次验证。未知学校也可以使用，只需提供正确的门户 URL。

## 自动认证

自动登录是按学校实现的可选 provider：

```bash
scholar-fetch campus list
scholar-fetch campus use fudan
scholar-fetch auth login
```

凭据通过统一后端管理：

```bash
scholar-fetch auth setup
scholar-fetch auth logout
```

`auto` 优先 Python keyring，其次 `secret-tool`，不会静默回退明文文件。旧 JSON 仅在显式 `credential_store=file` 时使用。

要求：

- 用户显式选择 provider；
- 凭据不得出现在命令行、环境变量或日志；
- 浏览器必须使用独立进程组和网络隔离；
- 验证码、MFA、页面结构变化时停止并回退到手动认证；
- 页面成功后通道未恢复时进入冷却，避免重复提交密码。

## 状态

`scholar-fetch status --json` 返回：

- `ready`：通道可用；
- `login_required`：需要校园认证；
- `unsupported`：当前 provider 不认识该认证入口；
- `failed`：认证或通道检查失败。

## 配置

```json
{
  "campus_provider": "manual",
  "campus": {
    "portal_url": "https://your-campus.example.edu.cn",
    "timeout": 300
  }
}
```

自动 provider 可以在 `campus` 中保存自己的非秘密配置。密码由 keyring/secret-tool 管理，或由 provider 在每次登录时交互式读取。
