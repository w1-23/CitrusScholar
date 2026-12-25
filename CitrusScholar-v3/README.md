# CitrusScholar V3

> **发布范围说明**：本目录是服务端源码快照，包含 `server/`、`tools/` 及本说明；完整项目中的 `apps/desktop`、`corpus/`、`.runtime/`、`docs/` 等目录未包含在本次发布中。以下原始 README 保留用于说明总体架构与设计，其中部分路径、启动步骤描述的是完整环境；本仓库实际内容以根目录 [README.md](../README.md) 为准。

本地桌面科研工作台：Electron + React 前端，官方 **Pi SDK** 作为唯一 Agent 内核，服务器端只提供账号、模型代理、知识检索、联网/学术检索与发布通道。服务器不运行用户级 Agent。

```
CitrusScholar-v3/
├─ apps/desktop/          Electron 主进程 + Pi 内核 + React 渲染层 + 预装 Skills
├─ server/                FastAPI 网关（账号/模型/知识/网络/发布）
├─ corpus/raw/            科研 Markdown 语料（4911 篇）
├─ upstream/              审计后的上游源码（pi-mono、RAGFlow、Skills）
├─ deploy/                systemd user 服务、环境变量模板、安装脚本
├─ tools/                 建索引、验收、发布、内核联调脚本
└─ .runtime/              私有运行态：密钥、索引、发布包、验收报告（0600）
```

## 已实现

| 能力 | 位置 | 状态 |
|------|------|------|
| 邀请注册 / JWT / 角色 / 停用 | `server/app/routers/account.py` | 已验证 |
| 模型档位目录 + OpenAI 兼容代理（流式、工具、计费） | `server/app/routers/model.py` | 已验证 |
| 科研知识检索（**RAGFlow 官方**，无本地 fallback） | `server/app/knowledge/` | 已实现，待 Docker 权限部署 |
| 引用回查（源文档 / 片段上下文 / 高亮区间） | `knowledge/v1/sources/...` | 已验证 |
| 学术检索（OpenAlex / Crossref / Europe PMC / PubMed / DOI） | `server/app/services/academic.py` | 已验证（无密钥） |
| 模型网关（**OpenCode Go**，`x-opencode-session`） | `server/app/services/upstream.py` | 已实现，待 OPENCODE_API_KEY |
| 联网搜索 / 网页抓取（**DeepSeek 官方 API**） | `server/app/services/websearch.py` | 已实现，待 DEEPSEEK_API_KEY |
| Pi 内核 + 5 个远程工具 + 权限闸门 | `apps/desktop/electron/pi/` | 已验证（真实模型 + 真实检索） |
| 桌面 UI（会话/引用胶囊/上下文环/资料库/设置/主题） | `apps/desktop/src/` | 已验证（截图） |
| 本地资料库索引（SQLite/WASM，仅元数据） | `apps/desktop/electron/library.ts` | 已验证 |
| 研究用 Python 运行时（numpy/pandas/pandera/duckdb…） | `tools/setup_python_runtime.sh` | 已验证 |
| Linux AppImage 打包 + 发布通道 + 应用内检查更新 | `tools/publish_release.py` | 已验证 |
| 端到端验收（19 项） | `tools/acceptance.py` | 19/19 通过 |

## 快速开始

```bash
cd ~/piScholar/CitrusScholar-v3
bash deploy/install.sh            # 安装并启动 8083 网关
. .venv/bin/activate && PYTHONPATH=server python tools/acceptance.py
```

桌面端：

```bash
cd apps/desktop
npm run build && npm start                    # 开发运行
./release/CitrusScholar-3.0.2-x86_64.AppImage # 发布包
```

首次打开填写服务器地址（默认 `http://127.0.0.1:8083`，经 SSH 转发到达），用邀请码注册。
管理员初始密码在 `.runtime/bootstrap-admin.txt`，首次登录后请修改。

## 关键约定

- **唯一 Agent 内核**：会话、压缩、工具、Skills 全部走 Pi；没有自研 Agent Loop。
- **引用不虚构**：模型只看到 `[1][2]` 编号，内部 `source_id/chunk_id/citation_id` 只在工具 `details` 中，不进入模型上下文，也不出现在回答里。
- **密钥不下发**：模型 Key、DeepSeek Key 都在服务器 `.runtime/env`（0600）。
- **本地优先**：资料库、会话、产物都在 `CitrusScholarData/`；服务器只做检索与推理。
- **权限闸门**：Pi 的文件/命令工具受限在会话工作区，危险命令（sudo、rm -rf /、管道执行远程脚本等）直接拦截。

## 文档

原完整工程中的设计文档未随本次快照发布，包括：正式实施计划、架构与数据流、API 契约、与实施规范的差异、验收记录。当前说明请见仓库根目录 [README.md](../README.md)。
