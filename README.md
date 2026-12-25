# CitrusScholar

CitrusScholar 是面向柑橘科研的智能科研工作台，聚焦学术检索、知识库检索、引用回查、模型推理与科研数据分析等能力。本仓库是 **2026-12-25 整理的后端与服务端源码公开快照**。

> [!IMPORTANT]
> **专利保护声明**：CitrusScholar 相关技术方案受专利保护，专利权归权利人所有。本仓库不采用开源许可证；公开可见不构成任何专利、著作权或商业秘密许可。未经权利人书面授权，不得实施、复制、修改、分发或用于商业目的。详见 [PATENT-NOTICE.md](PATENT-NOTICE.md) 和 [LICENSE](LICENSE)。

## 2 分钟演示视频

<video controls playsinline preload="metadata" poster="https://raw.githubusercontent.com/w1-23/CitrusScholar/main/docs/poster.jpg" width="100%">
  <source src="https://raw.githubusercontent.com/w1-23/CitrusScholar/main/docs/CitrusScholar_V5.9_Final_1080p60.mp4" type="video/mp4">
  你的浏览器不支持内嵌视频，请使用下方链接打开。
</video>

[打开或下载演示视频（MP4，1080p60，2 分钟）](docs/CitrusScholar_V5.9_Final_1080p60.mp4)

视频标题为 **CitrusScholar | 新页 V5.9**，时长 02:00。原始母带为 1080p60 H.264，约 330 MB；受 GitHub 普通 Git 单文件 100 MB 上限约束，仓库 `docs/` 保存的是转码压缩版（H.264 High + AAC，91.8 MB / 87.6 MiB），母带原文件未上传。封面图见 [docs/poster.jpg](docs/poster.jpg)。

## 仓库结构

```text
CitrusScholar/
├── CitrusScholar-v3/
│   ├── README.md                 # 组件架构与设计说明
│   ├── server/                   # FastAPI 网关：账号、模型代理、知识检索、学术检索、发布等
│   └── tools/                    # 验收、索引/入库、发布与运行检查工具
├── citrusqa-edge/
│   ├── README.md
│   └── source/
│       ├── account_policy/       # 账号策略：邀请、额度、找回等
│       ├── admin_console/        # 管理员控制台服务端
│       ├── deployment/           # 部署与验收脚本、RAGFlow Compose/配置模板
│       ├── desktop-server/       # 桌面端/网关后端服务
│       ├── model_providers/      # 模型提供方目录与同步工具
│       ├── nginx/                # Nginx 反向代理配置模板
│       ├── support/              # 嵌入与桥接服务
│       ├── web-api/              # Web 后端 API
│       └── web-runtime/          # 问答运行时（Node.js 服务端）
├── selfcorpus/
│   └── .gitkeep                  # 仅保留空目录占位，不包含任何 SelfCorpus 源码或数据
├── docs/
│   ├── CitrusScholar_V5.9_Final_1080p60.mp4   # 2 分钟演示视频（转码版）
│   └── poster.jpg               # 演示视频封面
├── LICENSE                       # 专有权利与专利保留声明
├── PATENT-NOTICE.md              # 专利与知识产权声明
└── README.md
```

## 发布范围

### 已包含

- `CitrusScholar-v3/` 的 `server/` 与 `tools/` 源码，以及组件说明。
- `citrusqa-edge/source/` 中的后端/服务端模块与部署、Nginx 配置模板。
- `selfcorpus/` 仅作为**空目录占位**（Git 不跟踪空目录，因此用空 `.gitkeep` 保留目录）。
- 2 分钟演示视频的转码版和封面图。

### 有意排除

- **语料与数据**：所有论文语料、已审核文献库、`papers/`、`corpus/`、`selfcorpus` 内部源码/数据、`var/`、`library/`、上传与生成数据等，均不在本仓库中。
- **前端客户端**：`citrusqa-edge/source/web-app/`（React 网页前端）和 `desktop-app/`（Electron + React 桌面客户端）不提交。
- **生产密钥与状态**：`.runtime/`、`.venv/`、`.env`/`*.env`、`.npmrc`、API/JWT/SMTP/SMS 凭据、证书与私钥、数据库、登录会话、上传内容、日志、备份等均未带入。
- **依赖与构建产物**：`node_modules/`、`__pycache__/`、`.pytest_cache/`、`dist*/`、`build/`、`release/`、模型权重与 GPU 运行环境不提交。

## 使用说明

- 本仓库是**后端/服务端源码快照**，不是开箱即用的完整生产包。运行前需要自行准备 Python/Node 依赖、环境配置、语料、模型/外部服务，并单独部署前端客户端。
- 仓库不包含任何生产密钥或登录凭据；`CitrusScholar-v3/README.md` 等组件说明保留了原始工程的设计描述，其中提到的部分目录、完整部署步骤或内部运行路径属于完整环境；实际发布内容以本 README 为准。
- 部分与运行环境相关的默认值或路径请在本地按需调整，不要复用任何线上凭据或生产数据。
- 第三方组件、上游模板或依赖清单继续适用其原有版权与许可证；仓库中已保留相关 `LICENSE`/`UPSTREAM.md` 等声明。

## 专利与许可

本仓库及其中的源码、文档、演示视频、封面图等材料受著作权和专利法保护。**专利权保留**；未授予任何明示或默示的专利实施许可或其他使用许可。商业使用、技术实施、复制、修改、再分发、再许可或其他利用，请事先取得权利人书面授权。

完整条款见 [PATENT-NOTICE.md](PATENT-NOTICE.md) 与 [LICENSE](LICENSE)。本说明不构成法律意见，具体专利保护范围与状态以权利人正式法律文件为准。
