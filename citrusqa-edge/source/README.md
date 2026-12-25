# citrusqa-edge / source

本目录包含 CitrusScholar 服务端各后端模块及部署/代理配置模板：

- `account_policy/`：邀请、配额与账号策略；
- `admin_console/`：管理员控制台服务端；
- `deployment/`：部署检查脚本、RAGFlow Compose 与配置模板；
- `desktop-server/`：桌面端/网关后端；
- `model_providers/`：模型提供方目录与同步脚本；
- `nginx/`：Nginx 反向代理配置模板；
- `support/`：嵌入服务与桥接服务；
- `web-api/`：Web 后端 API；
- `web-runtime/`：Node.js 问答运行时服务端。

**未包含**：React 网页前端（`web-app/`）、Electron/React 桌面客户端（`desktop-app/`）、语料与文献数据、数据库、会话、上传内容、运行日志、模型权重、`.runtime/`、虚拟环境、`node_modules/` 及任何生产凭据。

本目录是源码快照，不是可直接启动的完整生产包。请按自己的环境准备依赖、配置文件、语料及外部服务；不要复用线上密钥或生产数据。

专利与许可声明见仓库根目录的 [PATENT-NOTICE.md](../../PATENT-NOTICE.md) 和 [LICENSE](../../LICENSE)。
