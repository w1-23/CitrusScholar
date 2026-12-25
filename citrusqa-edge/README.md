# CitrusQA Edge 服务端与部署配置

本目录是 CitrusScholar 服务端工程的一部分，提供后端服务模块、部署模板和配置示例。

```text
source/
├── account_policy/    # 账号策略：邀请、额度、找回等
├── admin_console/     # 管理员控制台服务端
├── deployment/        # 部署/验收脚本与 RAGFlow 配置模板
├── desktop-server/    # 桌面端与网关后端
├── model_providers/   # 模型提供方目录和同步脚本
├── nginx/             # Nginx 反向代理配置模板
├── support/           # 嵌入与桥接服务
├── web-api/           # Web 后端 API
└── web-runtime/       # 问答运行时服务端（Node.js）
```

## 发布范围说明

- 本仓库**只包含后端与服务端源码**。React 网页前端 `source/web-app/` 和 Electron/React 桌面客户端 `source/desktop-app/` 不包含在本次发布中。
- 不包含任何语料、论文数据、文献库、生产数据库、登录会话、上传文件、运行日志、模型权重或生产密钥。
- 不包含 `.runtime/`、`.venv/`、`node_modules/`、构建产物和发布包。
- 原始内部生产部署记录已从本说明中移除；`source/deployment/`、`source/nginx/` 等目录保留的配置属于通用参考模板。运行前请按自己的独立环境配置路径、端口、域名、凭据和语料，不要复用任何线上密钥或数据。
- 各目录的具体启动、校验方式请参考对应代码、requirements/pyproject 与配置文件；部分脚本是原完整工程中的验收或发布辅助脚本，可能需要自行调整路径和外部服务配置。

本项目相关技术方案受专利保护，详见仓库根目录的 [README.md](../README.md)、[PATENT-NOTICE.md](../PATENT-NOTICE.md) 和 [LICENSE](../LICENSE)。
