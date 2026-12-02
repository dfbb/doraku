# Doraku 实现设计文档

> **日期**：2026-12-02  
> **状态**：已确认（2026-12-02，基于 `docs/design.md` 与架构讨论沉淀）  
> **覆盖范围**：全局架构与跨阶段契约 + **M1（核心研究与创作闭环）完整实现规格** + M2/M3 预留边界

---

## 1. 目标、意图与核心原则

### 1.1 意图与为什么这样做

Doraku 是一个持续演化的个人研究与写作工作台，围绕本地 Markdown Wiki 沉淀个人知识库，随时回答四个问题：

1. **今天有什么值得我读？**（去重、跨领域配额、基于已有知识增量的推荐与一句话理由）
2. **这个领域我已经知道什么？**（可溯源的增量编译专题页，含进展、分歧与开放问题）
3. **我在这个问题上怎么想，什么时候改变过看法？**（带生效时间、成立条件、触发证据与版本链的个人观点库）
4. **我要向这批听众讲什么？**（从已确认观点版本与证据出发，生成可编辑的演讲 Markdown / PPTX / 讲稿与文章，并支持反向追踪受影响旧作品）

**核心产品原则（贯穿所有数据模型与交互）**：严格分离**材料质量（1–5 星）**、**当前兴趣（关注方向）**与**个人立场（已批准观点）**。用户可给一篇反对自己立场的文章打五星并置顶阅读，而不改变个人观点库；收藏仅表达保存意愿，改星仅改变质量分，只有批准提案才变更个人立场。

### 1.2 分阶段目标、非目标与反目标

#### 阶段路线（已确认）

| 阶段 | 名称 | 核心交付 |
| --- | --- | --- |
| **M1（当前细化目标）** | 核心研究与创作闭环 | Linux 常驻 Python 守护进程（原生 Linux `systemd --user`/CLI + Docker 容器供 macOS 访问）、Markdown Vault + SQLite 索引与版本引擎、手工上传（个人文稿/书/链接/Skill）与 OPML/RSS 采集、LLM 批处理（冷启动三草案、星级评分、今日推荐、增量 Wiki、提案与预测）、Pi Agent RPC 结合 Skills 交互生成/重导 PPTX 与文章、由 `gemini-frontend-design` 设计的内嵌构建式 React/Vite WebGUI |
| **M2** | 全渠道采集与终端工作流 | Python `Textual` TUI、Agent Reach 主动搜索（GitHub/arXiv/X）、5 个私有社媒收藏插件（知乎/X/微博/YouTube/HN，基于 Cookie 文件导入如 `test/chrome-cookies.txt` 与 WebGUI 凭据管理） |
| **M3** | 桌面入口与扩展生态 | 轻量 Python 桌面 Widget 宿主（内置「今日推荐」「待审观点」卡片与第三方插件机制，通过 HTTP/SSE 连接 Linux/Docker 后台） |

#### 显式非目标（M1 明确不做）

- **仅支持 Linux 平台运行后台，不做原生 macOS 守护进程与 Windows 适配**：macOS 统一通过 Docker 运行后台镜像并经由宿主机 `127.0.0.1:7788` 访问 WebGUI / API（M2 TUI 与 M3 Widget 亦通过同一 HTTP/SSE 端口接入）。
- **M1 不实现 TUI、桌面 Widget 与 5 个社媒私有收藏抓取逻辑**（但 M1 必须把统一的 HTTP/SSE API、插件注册接口、任务状态机与 Widget 视图数据结构定稳；WebGUI 对 M2 平台如实显示「未启用/待接入」，确保粘贴链接和手工上传走完全流程）。
- **不引入外部基础设施服务**：不依赖 Redis、Celery、独立向量库、外部 Wiki 编译器或本地 Office/LibreOffice。

#### 反目标（即使功能跑通也算失败的情况）

- **静默改写个人立场**：LLM 在未经用户批准的情况下直接修改 `wiki/me/` 正式方法论、世界观或已确认观点。
- **重跑覆盖人工判断**：重新抓取、重算评分或重启守护进程后，用户的手工星级、人工编辑的 Markdown 或已完成游标被覆盖丢失。
- **黑盒不可溯源**：专题段落、观点提案或生成作品中的关键论断无法点击回溯到具体原始文档版本及定位（段落/章节/页码/时间点）。
- **泄露或混淆凭据与知识库**：API Token、Cookie 或私人正文被写入调试日志或混入可分享的 Markdown 知识库目录；`3rd/` 或 `test/` 被误提交进 Git。
- **污染宿主机全局环境**：在系统全局安装 `uv`、Python 包、Node 包或修改用户全局 `~/.agent-reach` / `~/.pi`。

---

## 2. 硬约束与运行环境边界

1. **运行目标（Linux 专用 + macOS 通过 Docker 访问）**：
   - 后台守护进程与第三方工具链**只支持 Linux 平台**（原生支持 Linux `arm64`/`x86_64`，与当前 Lima Linux VM、Linux 主机及 Docker Linux 容器完全同构）。
   - **macOS 访问方式**：提供标准 `Dockerfile` 与 `docker-compose.yml`（含 Python、Node 22.19+、开源中文字体如 Noto Sans CJK 与运行组件），macOS 宿主机通过 Docker 启动后台并将容器端口映射到宿主机 `127.0.0.1:7788`，浏览器打开即用；Vault 目录与私密运行目录分别挂载宿主机持久卷（支持中文与空格路径）。
2. **`3rd/` 全隔离（纯 Linux 单一布局）**：所有第三方运行时、包环境、CLI 工具与参考源码均安装在项目根目录的 `3rd/` 下，不再维护跨 OS 双份二进制：
   - `3rd/refs/`：只读参考仓库（已克隆 `Horizon`、`ai-research-arm`、`llm-wiki-compiler`、`Agent-Reach`、`karpathy-llm-wiki`）。
   - `3rd/runtime/`：Linux 独立运行环境，包含 `uv` 二进制、Python 解释器与虚拟环境 `venv/`、Node.js 22.19+、`pi/`（官方 `@earendil-works/pi-coding-agent`）、`pi-config/` 和 `agent-reach-home/`（通过 `HOME` 隔离，遵循 `Agent-Reach/agent_reach/utils/paths.py` 禁止符号链接的安全约束）。
   - 统一提供 `scripts/setup-3rd.sh`，检测 Linux 架构（`aarch64`/`x86_64`）并自动把 `uv`、Python venv、Node、Pi Agent 与本地源码版 `Agent-Reach`（绝不从 PyPI 安装同名假包）装配到 `3rd/runtime/`；Docker 镜像构建复用同套依赖清单。
3. **Git 忽略规则**：`3rd/`、`test/`、本地运行数据与密钥目录必须写入 `.gitignore`，绝不提交到仓库。
4. **现有测试资源与环境变量**：
   - `test/rss.opml`：约 115 条真实订阅（涵盖 `wechat2rss`、`rsshub` 小宇宙播客、`api.xgo.ing` X 镜像和常规博客）。
   - `test/personal/`：`caifang/`（27 份带说话人与时间戳的访谈速记）、`speech/`（32 份演讲/PPT 文稿）、`think/`（8 份方法论/世界观/风格文档，含 `PPT写作风格指导方针与结构规范.md`）。
   - 环境变量：`DEEPSEEK_TOKEN`、`CLAUDE_TOKEN`、`GPT_TOKEN` 已就绪，对应 `docs/design.md` 末尾模型配置（批处理默认 `deepseek-flash` @ `https://api.deepseek.com/`，强模型 `claude-*` / `gpt-6.2-*` @ `https://sudocode.run`）。
   - 测试 Cookie 文件：统一存放在 **`test/chrome-cookies.txt`**（由用户在 macOS 宿主机导出后放入该路径，受 `.gitignore` 保护），Linux 后台与 Docker 容器直接读取该文件用于测试与 M2 联调，无需容器跨边界读取宿主机浏览器 Keychain。

---

## 3. 备选架构方案与选型结论

讨论阶段评估了三种均满足 `docs/design.md` 单后台原则的工程架构：

| 方案 | 核心设计 | 权衡 | 结论 |
| --- | --- | --- | --- |
| **方案 1：单 Python 守护进程 + 构建内嵌式 React/Vite SPA + Pi Agent/Skills 交互创作** | 单一 Python 进程（FastAPI + SQLite WAL/FTS5 + 自研阶段检查点调度）同时提供 `/api/v1` REST/SSE 接口并托管 React/TS 构建后的静态资源（WebGUI 视觉与交互通过 `gemini-frontend-design` 专项设计）；外部 CLI（`pi --mode rpc`、`agent-reach`、`yt-dlp`）作为受管子进程调用；PPTX 由 `Pi Agent` 加载 `skills/` 与用户交互生成与重导（不依赖硬编码默认模板） | 构建期多一步前端 TS 打包（复用 `3rd/` 内 Pi 本身需要的 Node.js），运行时仍仅 1 个常驻进程；并排阅读、逐句 diff 审批、内嵌 Markdown 编辑器与流式对话体验最佳，三端共用 API 最干净，且 PPTX 视觉表达不受固定母版束缚 | **已选定** |
| **方案 2：纯 Python 零编译栈（FastAPI + Jinja2/HTMX + 静态 JS 编辑器）** | 后台同方案 1，WebGUI 取消前端构建，改用服务端模板 + HTMX 局部刷新 + 预打包单文件编辑器 | 全仓库几乎纯 Python、零构建步骤；但原文锚点跳转、新旧观点并排改写审批、聊天中多材料上下文编排等富状态交互在 HTMX 下维护成本高 | 未采用 |
| **方案 3：主控进程 + 重任务子进程池 + React SPA** | 主控进程专职 API 与写锁，抓取/解析/编译全部拆入独立 Worker 子进程池 | 故障与内存隔离最强；但进程间取消、进度同步和日志串联复杂，在 M1 属于过早复杂化；外部 CLI 本身已是子进程，M2 引入浏览器抓取时可按需局部子进程化 | 未采用（留作 M2 局部演进选项） |

**选型理由**：方案 1 保持了单守护进程的极简运维模型（单一 Linux 进程 / 单 Docker 容器、一个写锁、一份日志流），又通过静态内嵌 SPA 满足第 6 节重交互的阅读、版本对比与长文编辑需求，同时天然对齐 M2 TUI 和 M3 桌面 Widget 的统一 API 契约。

---

## 4. 系统总体架构与目录布局

### 4.1 仓库与运行目录分离

项目代码、第三方隔离环境、用户知识库（可分享/可 Git 同步）和私密凭据严格解耦为四块路径：

```text
/Sites/doraku/                          # Git 仓库根目录
├── .gitignore                          # 忽略 3rd/、test/、.doraku-dev/ 等
├── pyproject.toml                      # Python 工程定义（uv 管理）
├── Dockerfile                          # Linux 后台发布镜像（含 Python/Node/Pi/Agent-Reach/Noto CJK 字体）
├── docker-compose.yml                  # macOS 通过 Docker 启动并映射 127.0.0.1:7788 访问
├── scripts/
│   ├── setup-3rd.sh                    # 在 Linux 下安装 uv/venv/node/pi/agent-reach 到 3rd/runtime/
│   └── doraku-ctl.sh                   # 自动注入 3rd/runtime PATH 启动 CLI/daemon
├── src/doraku/                         # Python 后台核心（四业务模块 + CLI）
│   ├── daemon/                         # 守护进程入口、互斥锁、systemd/Docker 启动、调度与恢复
│   ├── storage/                        # Vault Markdown 读写/锁/外部编辑检测 + SQLite DAL/FTS5
│   ├── ingest/                         # 上传解析、OPML/RSS、去重、SourcePlugin 协议与注册
│   ├── llm/                            # 模型路由、冷启动三草案、Horizon式评分/推荐、增量Wiki编译、提案/预测
│   ├── agent/                          # Pi Agent RPC 客户端、权限边界、Skills 装载与作品暂存校验入库
│   ├── api/                            # FastAPI REST + SSE 接口 + 托管前端静态产物
│   ├── plugins/                        # 统一插件注册中心（source / skill / widget）与诊断
│   └── observability/                  # 结构化 JSONL 日志、轮转、脱敏与查询
├── web/                                # React + TypeScript + Vite SPA 源码（经 gemini-frontend-design 设计，构建到 src/doraku/api/static/）
├── builtin_skills/                     # 随应用附带的默认创作/研究 Skill（含 speech-ppt、viewpoint-blog、social-post，同步至 Vault skills/）
├── docs/                               # 产品设计与工程规格
├── 3rd/                                # [gitignored] 全部第三方运行环境与参考源码
│   ├── refs/                           # 只读参考仓库（Horizon / ai-research-arm / llm-wiki-compiler / Agent-Reach / karpathy-llm-wiki）
│   └── runtime/                        # Linux 运行时（uv/python/venv/node/pi/pi-config/agent-reach-home）
└── test/                               # [gitignored] 真实测试语料（rss.opml、personal/、chrome-cookies.txt）
```

**用户数据两目录分离**（原生 Linux 与 Docker 容器共享同一套目录约定，仅挂载前缀不同）：

1. **可分享的知识库目录（Vault）**：原生 Linux 默认 `~/doraku-vault/`，Docker 容器内固定挂载 `/data/vault/`（支持中文与空格宿主机路径，内部全相对路径）：
   - `raw/`（按 `personal/`、`rss/`、`uploads/`、`bookmarks/`、`web/`、`assets/` 分目录，只增不覆写旧版）
   - `wiki/topics/`、`wiki/me/`、`wiki/proposals/`、`wiki/index.md`、`wiki/log.md`
   - `skills/`、`works/`
2. **私密运行与状态目录（Runtime/Secrets）**：原生 Linux 默认 `~/.local/share/doraku/`，Docker 容器内固定挂载 `/data/runtime/`（目录权限 `0700`，绝不与 Vault 混放）：
   - `config.yaml`（非密配置：Vault 路径、调度时间与时区、模型路由名、来源配置）
   - `secrets.env`（权限 `0600`；优先读取环境变量 `DEEPSEEK_TOKEN`/`CLAUDE_TOKEN`/`GPT_TOKEN`，允许在 WebGUI 写入本地 `secrets.env`）
   - `state/doraku.db`（SQLite 主库，WAL 模式）
   - `state/daemon.lock` 与 `state/daemon.pid`（单 Vault 互斥锁）
   - `state/cookies/`（M2 各平台登录态与导入的 Cookie，权限 `0600`）
   - `logs/doraku-YYYY-MM-DD.jsonl`（结构化技术调试日志，按大小/日期轮转，同时镜像到容器 stdout）

### 4.2 进程与通信拓扑

```mermaid
flowchart LR
    subgraph Clients["客户端（macOS 经 Docker 映射端口或 Linux 本机访问）"]
        Web["WebGUI (M1)<br/>React SPA @ 127.0.0.1:7788"]
        TUI["TUI (M2)<br/>Textual CLI"]
        Widget["桌面 Widget (M3)<br/>独立 Python 小窗宿主"]
    end

    subgraph Daemon["dorakud（Linux 原生 / Docker 容器单 Python 守护进程）"]
        API["交互模块<br/>FastAPI REST + SSE + 静态托管"]
        Sched["调度与恢复引擎<br/>SQLite 检查点队列 + 互斥锁"]
        Ingest["抓取与导入模块<br/>上传/OPML/RSS + SourcePlugin"]
        LLM["LLM 处理模块<br/>DeepSeek 批处理 + Wiki 编译 + 提案"]
        PluginReg["插件中心<br/>Source / Skill / Widget"]
        AgentBridge["Pi RPC 桥接与暂存校验<br/>Skills 沙箱 + 作品/提案回写"]
        Store["存储协调层<br/>Single-Writer 锁 + 引文校验"]
    end

    subgraph Subproc["3rd/runtime 隔离外部运行时 (Linux)"]
        Pi["Pi Agent (--mode rpc)<br/>Node.js + models.json -> sudocode.run"]
        AR["Agent Reach CLI<br/>独立 HOME"]
    end

    subgraph Data["持久层"]
        Vault["Markdown Vault<br/>raw/ wiki/ skills/ works/"]
        DB["SQLite (WAL + FTS5)<br/>索引 / 评分 / 游标 / 快照 / 任务"]
        Logs["JSONL 调试日志<br/>脱敏 + 轮转"]
    end

    Web & TUI & Widget <--> API
    API --> Store & Sched & AgentBridge & PluginReg
    Sched --> Ingest & LLM
    Ingest --> AR
    AgentBridge <--> Pi
    Ingest & LLM & AgentBridge --> Store
    Store --> Vault & DB
    Daemon --> Logs
```

> **网络与安全边界（我的暂定决策）**：原生 Linux 默认监听 `127.0.0.1:7788`；Docker 容器内通过 `DORAKU_HOST=0.0.0.0` 启动并在 `docker-compose.yml` 中仅映射宿主机 `127.0.0.1:7788:7788` 供 macOS 访问。接口默认校验本地启动生成的随机 Bearer Token（同机托管的 WebGUI 首页自动注入，CLI/TUI/Widget 从 `0600` 权限的 `runtime/state/session.token` 读取），防止本机网页跨站触发后台操作。

---

## 5. 数据模型与存储契约

### 5.1 Markdown 作为权威人类可读层

设计核心：**所有正文、引用、评分快照、审批结论、观点版本和作品元数据均可直接从 Markdown 读取**，即便删掉 SQLite 也能从 Vault 重建大部分知识与状态（任务运行历史、同步游标和抽取快照缓存属于 SQLite 运行态）。

#### 稳定标识与定位协议

- **文档 ID**：`doc_<12位ULID/Base32>`（全局稳定，重命名文件不改变 ID）。
- **文档版本**：`v1`、`v2`…… 原文发生变化时，保留旧快照 `raw/.../<slug>.v1.md`，新快照写入 `v2`，避免历史引文断链。
- **可定位锚点（零正文污染）**：
  - 因为 `raw/` 快照本身不可变（更新时新建 `v2` 文件），系统通过确定性 Markdown 块解析器为每份快照生成块索引表（存入 SQLite `doc_blocks`：`doc_id`, `version`, `block_id`, `speaker_role`, `speaker_name`, `timestamp`, `start_line`, `end_line`, `snippet`），不在 Markdown 段落中插入大量丑陋注释，保证 Obsidian 或任意编辑器直接阅读时完全清爽。
  - 引用统一写作 `[[doc_xxx@v1#p12]]`（书籍 `[[doc_xxx@v1#ch03:p45]]`、PDF `[[doc_xxx@v1#page=12]]`、音视频/访谈 `[[doc_xxx@v1#t=00:04:30]]`）。渲染时根据 `doc_blocks` 行号范围在右侧原文面板精准高亮，纯文本打开也一目了然。

#### 关键 Markdown Frontmatter 约定

**1. 原始归档文件（`raw/<category>/<YYYY>/<doc_id>-<slug>.md`）**：

```yaml
---
id: doc_01JXYZ...
version: 1
content_hash: sha256:...
title: "凤凰网对话方汉采访速记"
source_type: personal_interview   # personal_speech | personal_interview | personal_note | rss | web | book | bookmark | skill_source
author: "方汉"
is_self: true                     # 标识本人公开表达，进入个人时间线与方法论归纳
published_at: "2026-04-17"
occasion: "凤凰网专访"
canonical_url: ""
discoveries:                      # 同一内容多渠道发现记录（去重保留全部来源）
  - channel: manual_upload
    discovered_at: "2026-12-02T10:30:00+08:00"
    origin_ref: "test/personal/caifang/20260417-凤凰网对话方汉采访速记.md"
    collector_note: ""
evidence_cluster_id: null         # 多篇评论引用同一核心事实/实验时关联至同一集群
rating:
  auto_score: 4
  auto_reason: "包含一手研发Token消耗数据与潜知识框架，细节具体可核查"
  manual_score: null
  display_score: 4
  rated_at: "2026-12-02T10:35:00+08:00"
stance: unmarked                  # unmarked | agree | disagree | nuanced（独立于星级）
validity_period: "2026-04"        # 政经/数据类标注口径与适用时期
attachments: []                   # 相对路径，如 raw/assets/doc_xxx/original.pdf
---
```

对于访谈类（如 `caifang/`），归档转换器保留干净可读的对话格式与时间戳（如 `00:02:30`），并在 `doc_blocks` 索引表中标注每段的说话人角色（`interviewer` / `self` / `quoted`），确保归纳个人方法论时**绝不把主持人的话错当成本人观点**。

**2. 个人观点与版本链（`wiki/me/viewpoints/<vp_id>.md`）**：

```yaml
---
id: vp_01JXYZ...
title: "AI配音短剧的成本评估口径"
current_version: 2
status: active                    # active | superseded | archived
topic_ids: [topic_ai_dubbing]
updated_at: "2026-12-02T12:00:00+08:00"
versions:
  - version: 1
    statement: "AI配音已将多语言短剧交付成本降低50%以上"
    conditions: "单人旁白或低口型要求剧集"
    effective_from: "2026-05-01"
    trigger_proposal_id: null
    evidence_refs: ["doc_aaa@v1#p08"]
  - version: 2
    statement: "应以每分钟验收通过的成片总成本评价AI配音工具"
    conditions: "多人抢话且要求口型对齐的剧集"
    effective_from: "2026-12-02"
    supersedes_version: 1
    revision_reason: "制作日志显示多人对白返工工时吞噬了推理降价红利"
    trigger_proposal_id: prop_01J...
    evidence_refs: ["doc_bbb@v1#p14", "doc_ccc@v1#p03"]
---
```

正文保留各版本展开论证与历史脉络；三份基础个人档案放在固定路径：
- `wiki/me/methodology.md`（《我的方法论》，含草稿态/已确认态版本头）
- `wiki/me/worldview.md`（《我的世界观》）
- `wiki/me/focus.md`（《我目前关注的问题》，分四档：`long_term`、`current_focus`、`occasional`、`paused`）
- `wiki/me/predictions/<pred_id>.md`（预测记录：含独立 `confidence` 置信度、`quality_score`、`metrics`、`conditions`、`deadline`、`resolution_rule`、`review_status`、`review_outcome`）

**手工直接编辑与外部编辑的版本保留规则（我的暂定决策）**：
- 直接编辑 `methodology.md`、`worldview.md`、`focus.md` 时，写入前将上一版本快照归档至 `wiki/me/.history/<name>-<timestamp>.md` 并记录 `wiki/log.md`。
- 在 WebGUI 直接修改已确认观点 `wiki/me/viewpoints/<vp_id>.md` 的核心表述时，弹窗允许填写一句可选修改原因，自动递增 `current_version` 并将旧版完整保留在 `versions[]` 中；若外部编辑器直接改动文件，后台同步检测到哈希变化时自动备份变更前快照至 `wiki/me/.history/` 再更新 SQLite，确保永不丢失历史措辞。

**3. 提案文件（`wiki/proposals/<prop_id>.md`）**：

包含 `status`（`pending` / `needs_evidence` / `deferred` / `approved` / `rejected`）、`proposal_type`（`new_viewpoint` / `revise_viewpoint` / `methodology_patch` / `worldview_patch` / `prediction_draft`）、`target_id`、`old_statement`、`proposed_statement`、`evidence_refs`、`applied_methods`、`model_inference_steps`、`strongest_counter`、`scope_conditions`、`verification_plan`。用户批准或改写批准后，由 Python 后台在写锁内同时更新目标 `wiki/me/` 文件、写回提案的 `status: approved` 与 `resulting_version`，并追加 `wiki/log.md`。

**4. 作品目录（`works/<YYYY-MM-DD>-<slug>/`）**：

- `source.md`（正文或逐页 PPT 源稿，frontmatter 记录 `work_type: ppt | blog | social`、`status: draft | finalized`、`audience`、`duration_min`、`used_viewpoints: [{id, version}]`、`citations: [...]`）
- `speaker_notes.md`（独立导出的配套发言稿）
- `deck.pptx`（与 `source.md` 位于同一作品目录）
- 已定稿（`finalized`）作品冻结快照；当某个 `vp_id` 升版时，SQLite `work_citations` 立即可反查所有受影响的旧作品并提示。

### 5.2 SQLite 索引、状态与锁机制

SQLite 位于 `runtime/state/doraku.db`，启用 `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`。核心表设计：

| 表组 | 表名 | 职责 |
| --- | --- | --- |
| 文档与去重 | `documents`、`document_versions`、`doc_blocks`、`discoveries`、`evidence_clusters` | 规范化 URL/内容哈希去重、段落/说话人/时间戳定位索引、多发现路径归集、同源证据集群关联 |
| 评分与推荐 | `ratings`、`daily_recommendations`、`user_feedback` | 严格分离 `auto_score`/`manual_score`/`display_score` 与 `stance`；保存每日推荐快照、理由与「减少此类推荐」负反馈 |
| Wiki 与编译 | `wiki_pages`、`page_links`、`extraction_snapshots`、`file_sync_stamps` | 专题索引、正反向引文关系、按 `(doc_hash, prompt_ver, model)` 缓存的抽取快照、外部编辑器变更检测时间戳/哈希 |
| 立场与作品 | `viewpoints`、`viewpoint_versions`、`proposals`、`predictions`、`works`、`work_citations` | 观点版本树、待审列表、到期预测扫描、作品对观点版本的反向依赖 |
| 全文检索 | `search_fts`（FTS5 `tokenize='trigram'`） | 支持中英文子串精确与模糊检索，覆盖 `raw`、`wiki/topics`、`wiki/me`、`skills`、`works` |
| 调度与游标 | `sources`、`source_cursors`、`jobs`、`job_items`、`job_phases` | 来源健康态、增量游标、幂等任务队列、按条目/阶段记录检查点与重试计数 |
| 对话与插件 | `chat_sessions`、`chat_messages`、`plugins_state` | WebGUI 与 TUI 共享会话记录与上下文绑定、插件启停及诊断状态 |

#### 单写者锁与外部编辑兼容（借鉴 `llm-wiki-compiler`）

- 进程级互斥：守护进程启动时对 `runtime/state/daemon.lock` 加 `fcntl.flock`，防止同一 Vault 被两个实例同时调度。
- 写锁协调：所有修改 Vault Markdown 或提交审批的写操作必须通过 `StorageCoordinator` 串行获取内部异步写锁，执行「校验引文存在性 → 原子临时文件写入 + `os.replace` → 更新 SQLite 索引与 `file_sync_stamps` → 更新 `wiki/index.md` / `wiki/log.md`」。
- 外部编辑感知：若用户用 Obsidian 或 VSCode 直接改了 Vault 内的 Markdown，后台在读取/编译前比对 `file_sync_stamps` 的 `(mtime, sha256)`，检测到外部修改时先重解析 frontmatter 与正文同步回 SQLite（**绝不覆盖用户手工改动**），再继续增量编译。

---

## 6. 四个核心业务模块详细设计

### 6.1 模块一：抓取与导入（`doraku.ingest`）

#### 统一来源插件协议

```python
class SyncOutcome(StrEnum):
    SUCCESS = "success"
    ZERO_NEW = "zero_new"
    PARTIAL_SUCCESS = "partial_success"
    AUTH_EXPIRED = "auth_expired"
    CONTENT_FETCH_FAILED = "content_fetch_failed"
    DEPENDENCY_MISSING = "dependency_missing"

class SourcePlugin(Protocol):
    id: str
    name: str
    version: str
    kind: Literal["rss", "bookmark", "search", "upload"]

    async def check_health(self) -> HealthReport: ...
    async def list_new_items(self, cursor: dict | None) -> ListResult: ...
    async def fetch_item_content(self, item_ref: ItemRef) -> FetchedContent: ...
```

- 游标推进规则：**只有某批次条目完成抓取或显式落入「待补抓（`retry_pending`）」队列后，才推进该来源的 `source_cursors`**。单条正文抓取失败不阻塞同源其他条目，也不丢失失败记录，后续独立续抓。

#### M1 内置导入器与采集器

1. **个人文稿导入器（Personal Importer）**：
   - 引导页采集并持久化 `profile.owner_name`（本人姓名）与 `profile.owner_aliases`（别名，可选），作为访谈说话人角色识别的基准。
   - 支持单文件/文件夹批量上传（兼容 `test/personal/{caifang,speech,think}` 目录树），支持用户指定或自动推断 `source_type`（演讲/采访/思考笔记/Skill）、`author`、`is_self`、`published_at`（解析文件名前缀 `YYYYMMDD-` / `YYYYMM-` 及文内元信息）和 `occasion`。
   - 访谈解析器按行识别 `姓名：` / `姓名:` 与 `00:02:30` / `00：02:30` 时间戳，结合 `owner_name`/`owner_aliases` 把文本拆成带说话人角色的 `doc_blocks`，自动区分提问者、本人回答与转引。
   - 对类似 `PPT写作风格指导方针与结构规范.md` 的方法/规范文件，支持一键归入 `skills/` 作为可复用 Skill 并保留原始出处。
2. **通用文件与链接导入器**：
   - Markdown / TXT 直读；PDF 用 `pymupdf`（保留页码锚点 `#page=N`）；EPUB 用 `ebooklib` + `BeautifulSoup`（按章节拆段并保留 `#chNN:pMM`）；音视频保存为附件并支持附带字幕/SRT/VTT 解析（保留时间戳锚点）；粘贴 URL 先走轻量 HTTP + `trafilatura` 正文抽取，失败或命中特定站点时平滑回退到 `Agent-Reach` 的 `web`/渠道抽取。
3. **OPML 与 RSS 采集器**：
   - 解析标准 OPML（兼容带分组和像 `test/rss.opml` 一样的扁平列表），按规范化 `xmlUrl` 合并重复订阅。
   - **冷启动两阶段与流量护栏（我的暂定决策）**：兴趣草案生成前先收集近期 RSS 条目元数据（默认回溯 7 天、单源最多 10 条、冷启动初筛池上限默认 300 条，均可配置）；兴趣草案就绪后，按每批 10–20 条合并调用 DeepSeek 做标题+摘要批量初筛，再对命中或摘要过短且主题接近者（冷启动默认精读前 30–50 条，其余元数据保留可检索与手工触发精读）抓正文、评分并入库。
   - **针对 `test/rss.opml` 实测场景的健壮性**：支持 `wechat2rss`、`rsshub` 小宇宙播客（提取 show notes + 音频链接元数据，不强拉数百 MB 音频以免阻塞）、`api.xgo.ing` 推文流；按主机域名限速（默认单域名并发 ≤ 2）并指数退避重试，记录各 feed 独立健康状态。
4. **去重与跨报道关联**：
   - 严格去重键：规范化 URL（剥离 `utm_*` 等追踪参数）+ 归一化标题/正文 SimHash 或 SHA-256。命中同一材料时**只保留一条 `documents` 主记录**，将新入口追加到 `discoveries`。
   - 同一事件/实验的多篇转述与评论分别保存各自正文，在 LLM 评分/编译阶段关联同一 `evidence_cluster_id`，便于综合判断时识别独立信源与同一原始证据。

#### M2 预留采集契约（M1 仅落接口与状态展示）

- `AgentReachAdapter`：封装对 `3rd/runtime/venv/bin/agent-reach` 的子进程调用（固定注入 `HOME=3rd/runtime/agent-reach-home` 且校验路径无 symlink），解析标准 JSON envelope，用于 M2 主动搜索（GitHub/arXiv/X）和公开内容读取。
- 5 个私有收藏插件占位（`zhihu`、`x`、`weibo`、`youtube`、`hackernews`）：在插件注册表中声明并报告 `status: planned_m2`（并兼容读取 `test/chrome-cookies.txt` 供 M2 联调与验证），WebGUI 导入页如实展示接入状态且不阻断其他来源。

### 6.2 模块二：LLM 处理与知识编译（`doraku.llm`）

#### 模型路由与配置

统一通过薄封装 `LLMRouter` 读取 `config.yaml`，直接兼容 `docs/design.md` 末尾给出的模型清单与协议字段：

| 通道角色 | 默认配置（可切换） | Endpoint 与鉴权环境变量 | 协议与映射 |
| --- | --- | --- | --- |
| 日常批处理（筛选/评分/Wiki 编译/提案初稿） | `deepseek-flash`（允许设置 `max_output_tokens` 上限至 `393216`，常规任务默认 `8192`） | `https://api.deepseek.com/` / `${DEEPSEEK_TOKEN}` | `openai_completion`（Python `httpx`/OpenAI 兼容直连） |
| 深度讨论与创作（Pi Agent · Claude 组） | 默认 `claude-sonnet-5-5`（可选 `claude-opus-5-5`、`claude-fable-5-2`） | `https://sudocode.run` / `${CLAUDE_TOKEN}` | `anthropic_message` → Pi `models.json` `api: "anthropic-messages"` |
| 深度讨论与创作（Pi Agent · GPT 组） | 可选 `gpt-6.2-sol`、`gpt-6.2-astra` | `https://sudocode.run` / `${GPT_TOKEN}` | `openai_completion` → Pi `models.json` `api: "openai-completions"`（亦支持 `openai_response` → `openai-responses`） |

批处理通道统一执行结构化 JSON Schema 校验与失败自动重试；用户在 WebGUI 设置页可随时切换默认强模型与批处理模型。

#### 冷启动双轨并行管线

用户提交首次导入配置后，守护进程立即创建两个并行后台任务组：
1. **资料归档轨**：并行处理已上传文件、OPML 解析、RSS 条目拉取与正文归档；单条归档完成即刻对 WebGUI 可见（支持边导入边阅读）。
2. **个人资料归纳轨**：对已就绪的 `is_self=true` 个人文稿分批做「分析方式 / 公开判断 / 关注议题」结构化抽取，再聚合生成三份可编辑草案：
   - `《我的方法论》`：仅聚合跨时期/跨案例重复出现的分析方式，每条必带可点击原话引用 `[[doc_xxx@v1#...]]` 与代表案例。
   - `《我的世界观》`：按时间线梳理不同时期判断，标出前后一致与已演化的位置。
   - `《我目前关注的问题》`：综合用户主动填写的问题、近期表达与 OPML 候选方向，分为长期/当前重点/偶尔探索/暂停四档。
- **生效规则**：`focus` 草案立即生效用于首轮推荐，用户编辑后下一轮生效；`methodology` 与 `worldview` 必须经用户确认后才进入正式版，后续新归纳只能以「旧句 vs 建议新句」提案呈现。

#### 多文体质量评分引擎（借鉴 `Horizon` Profile）

- 为不同材料类型（`paper`、`policy_econ`、`interview`、`book`、`skill`、`news_analysis`、`work`）定义独立评分 Profile（YAML 配置），映射到统一 1–5 星锚点（对应 `docs/design.md` 4.2 节表）。
- 严格保留 `auto_score`、`auto_reason`、`manual_score`、`display_score = manual_score ?? auto_score`。重跑或重新评分仅更新 `auto_score`/`auto_reason`，永不覆盖 `manual_score`。
- `stance`（个人态度）和 `prediction.confidence`（预测置信度）独立字段存储，与星级正交。

#### 今日阅读推荐排序（借鉴 `Horizon` 去重与配额）

每日（及用户点击「刷新推荐」时）按四维加权排序：
1. **质量分**（优先人工分）
2. **当前相关性**（匹配 `wiki/me/focus.md` 中 `current_focus` > `long_term` > `occasional`，降低命中「减少此类推荐」反馈的权重）
3. **Wiki 信息增量**（相对已有专题页提供了新数据、新案例、独立复现或强反证）
4. **时效与重浮机制**（近期新稿优先；旧资料因近期新证据触发关联时允许重新入选并注明适用时期）

排序后执行两步后处理：
- **事件聚类**：同一 `evidence_cluster_id` 合并为一张主推荐卡，折叠展开独立来源与反方文章。
- **领域配额**：当多个重点关注领域同时活跃时，按领域上限分配槽位，防止单一热点占满今日阅读。
- 每条生成一句面向用户已有知识的「为什么今天值得读」。

#### 增量 Wiki 编译（借鉴 `llm-wiki-compiler`）

1. **阶段 1 · 结构化抽取（可缓存）**：对新入库（或版本更新）的 3 星及以上材料（或用户主动收藏/上传的任意材料）抽取核心事实、实体、数据与主张，带段落定位锚点，按 `(doc_id, version, content_hash, prompt_ver, model)` 存入 `extraction_snapshots`。未变化文档重跑时 100% 复用快照。
2. **阶段 2 · 受影响专题识别**：结合 `wiki/index.md` 与 FTS5 匹配现有 `wiki/topics/*.md`；优先更新受影响的已有专题，仅当出现持续独立的新概念/新分歧时创建新专题页。
3. **阶段 3 · 局部编译与校验**：只重写受影响专题，保留「当前进展 / 主要分歧 / 开放问题 / 原始出处」结构，关键数据注明适用时期；落盘前通过引文校验器确认所有 `[[doc_xxx@vN#...]]` 真实有效，随后更新 `wiki/index.md` 与 `wiki/log.md`。

#### 观点提案与预测复盘

- 每日编译后，将新抽取事实与已确认的 `methodology`、`worldview`、`viewpoints`、`predictions` 比对；**设置实质变化门槛**，无实质证据或仅重复已知信息时不创建提案（允许当天 0 待审）。
- 提案卡片固定输出 4 个区块（建议表述及旧/新句 diff、推导依据含原证/方法/模型推断三层区分、最强反方与适用条件、验证方式或预测判定规则）。
- 定时扫描 `predictions.deadline <= today` 且未复盘条目，自动置入今日阅读的「到期预测」区。

### 6.3 模块三：Pi Agent RPC 集成与 Skills 交互创作（`doraku.agent`）

#### Pi Agent 运行时隔离与配置

- 使用 `3rd/runtime/node/`（Linux Node.js 22.19+）本地安装官方包：`npm install --prefix 3rd/runtime/pi --ignore-scripts @earendil-works/pi-coding-agent`，绝不污染全局 npm。
- 通过独立配置目录 `3rd/runtime/pi-config/` 运行，由 Python 后台根据 `config.yaml` 动态生成 `models.json`（使用环境变量引用 `$CLAUDE_TOKEN` / `$GPT_TOKEN`，绝不把明文 Key 写入磁盘）。
- 守护进程按会话拉起并管理 `pi --mode rpc --provider <p> --model <m>` 子进程，异步读写 JSONL 命令与事件流，并转换成统一 SSE 事件推送给 WebGUI（及 M2 TUI）。
- 在 `3rd/runtime/venv/` 内预装 PPTX 与可视化辅助依赖（如 `python-pptx`、`Pillow`、`matplotlib` 等，以及按需提供 `pptxgenjs`），并在 Linux/Docker 运行环境预置开源中文字体（Noto Sans CJK），让 `skills/` 里的 PPT 创作技能开箱即可稳定生成带中文排版与配图的真实 `.pptx`，无需外部 Office。

#### 写入权限边界（区分只读知识库与暂存创作区）

- **两层沙箱隔离**：
  1. **Vault 严格只读**：Pi 进程不得直接修改 `raw/`、`wiki/me/`、`wiki/topics/` 或正式 `works/`，防止绕过审批流与版本链（通过权限扩展约束写入路径并把 Pi 工作目录固定在 `runtime/staging/<session_id>/`，且 Python 后台在落盘前额外执行目录完整性与引文校验）。
  2. **暂存区受控创作**：在 `runtime/staging/<session_id>/` 内，Pi Agent 可运行已装载 `skills/` 指定的构建脚本与文件输出，用于交互产出 Markdown 源稿、图表素材、`speaker_notes.md` 与 `deck.pptx`。
- 当用户在对话中确认「批准某个改写后的观点」或触发作品落盘/导出时：
  - Python 后台校验 `staging/<session_id>/` 产物中的引文（`viewpoint_id@version` 与 `doc_id@vN#anchor`）完整有效；
  - 由 `StorageCoordinator` 在单写者锁内原子写入 `wiki/me/` 或 `works/<YYYY-MM-DD>-<slug>/`（同时归档 `source.md`、`speaker_notes.md`、`deck.pptx` 及本次生成的构建脚本/风格说明以备后续微调），并更新 `wiki/index.md`、`work_citations` 与 `wiki/log.md`。

#### 创作 Skill 与 PPTX 交互生成/重导流程

1. **Skill 驱动（无硬编码默认模板）**：
   - 兼容 `Pi Agent` 的 `SKILL.md` 格式，位于 Vault 的 `skills/<skill_name>/SKILL.md`（首版内置 `speech-ppt`、`viewpoint-blog`、`social-post` 三个可编辑基础 Skill，并支持把 `test/personal/think/PPT写作风格指导方针与结构规范.md` 直接导入为风格 Skill 或参考规则）。
   - **PPTX 不走固定写死模板**：由 `Pi Agent` 读取选定观点版本、关联原始证据、用户输入的受众/时长以及当前选用的 PPT Skill，通过多轮对话或单轮创作指令设计叙事大纲、逐页结构、图表/排版决策，并借助 Skill 里的生成流程在暂存区产出 `source.md`、`speaker_notes.md` 与 `deck.pptx`。
2. **PPT 源稿格式（兼容用户现有规范）**：
   - 顶层 YAML frontmatter（保存作品元数据、`skill_id`、`used_viewpoints`、`citations`）+ 文件头 blockquote 元信息（`> PPT 文案 · ...`）。
   - `# 幕标题`、`## P01 · 页面标题`（或 `## SLIDE 01 · 页面标题`）、页内简洁格式（屏幕核心句 + ≤3 条要点 + 表格 + `>` 讲稿 + `**旁白**`）与精细格式（`**屏幕标题**`、`**屏幕主张**`、`**屏幕文字**`、`**核心图表／画面**`）。
3. **编辑 Markdown 后通过 Pi + Skill 重新导出 PPTX**：
   - 用户在 WebGUI 内嵌编辑器修改 `source.md`（例如调整页序、改写论断或增删要点）后点击「重新导出 PPTX」时，后台自动把修改后的 `source.md`、原作品使用的 Skill 及前次视觉设定提交给 `Pi Agent`（流式展示执行进度，也允许用户在对话中继续提排版要求如「第 3 页改为左右对比图」），重新生成新版 `deck.pptx` 和同步更新的 `speaker_notes.md`，经 Python 校验元数据与引文后覆盖作品草稿并保留版本追踪。

### 6.4 模块四：统一接口、客户端与插件中心（`doraku.api` & `doraku.plugins`）

#### 统一本地 REST + SSE 接口（`/api/v1/`）

WebGUI（M1）、TUI（M2）、桌面 Widget（M3）全部消费同一组端点，无任何私有旁路：

| 领域 | 核心端点 |
| --- | --- |
| 系统与健康 | `GET /api/v1/health`、`GET /api/v1/config`、`PATCH /api/v1/config`、`GET /api/v1/plugins`、`POST /api/v1/plugins/{id}/diagnose` |
| 冷启动与导入 | `POST /api/v1/onboarding/upload`、`POST /api/v1/onboarding/opml`、`POST /api/v1/onboarding/url`、`POST /api/v1/onboarding/start`、`GET /api/v1/onboarding/drafts`、`PUT /api/v1/onboarding/drafts/{kind}`、`POST /api/v1/onboarding/drafts/{kind}/confirm` |
| 今日阅读与评分 | `GET /api/v1/feed/today`、`POST /api/v1/feed/refresh`、`PATCH /api/v1/documents/{id}/rating`、`PATCH /api/v1/documents/{id}/stance`、`POST /api/v1/feed/feedback` |
| Wiki 与检索 | `GET /api/v1/search?q=&scope=`、`GET /api/v1/wiki/tree`、`GET /api/v1/wiki/page?path=`、`PUT /api/v1/wiki/page`、`GET /api/v1/documents/{id}`（含版本列表与段落锚点定位）、`GET /api/v1/wiki/log` |
| 观点提案与预测 | `GET /api/v1/proposals`、`POST /api/v1/proposals`（支持从编辑器选中一句送审）、`POST /api/v1/proposals/{id}/action`（approve/edit_approve/needs_evidence/defer/reject）、`GET /api/v1/viewpoints/{id}/history`、`GET /api/v1/viewpoints/{id}/affected-works`、`GET /api/v1/predictions/due`、`POST /api/v1/predictions/{id}/review` |
| 对话与创作 | `GET /api/v1/chat/sessions`、`POST /api/v1/chat/sessions`、`POST /api/v1/chat/sessions/{id}/messages`（SSE 流式返回 Pi 事件）、`GET /api/v1/skills`、`POST /api/v1/works/generate`、`GET /api/v1/works/{id}`、`PUT /api/v1/works/{id}/source`、`POST /api/v1/works/{id}/export-pptx`、`GET /api/v1/works/{id}/download/pptx` |
| 任务与调试日志 | `GET /api/v1/jobs`、`GET /api/v1/jobs/{id}`、`GET /api/v1/jobs/stream`（SSE 实时进度）、`POST /api/v1/sources/{id}/sync`、`GET /api/v1/logs?level=&module=&job_id=&source=&since=`、`PATCH /api/v1/logs/debug-modules` |
| Widget 视图（M3 契约） | `GET /api/v1/widgets/cards`、`GET /api/v1/widgets/cards/{card_id}`（返回标题、摘要条目、角标数、`updated_at` 与 WebGUI deep-link URL） |

#### M1 WebGUI 信息架构与设计规范（React + TypeScript + Vite）

- **前端设计方法（已确认）**：WebGUI 的视觉语言、版面体系、配色、字体排版与微动效在实现阶段统一通过 **`/demolab:gemini-frontend-design`**（`gemini-frontend-design` skill）专项设计，打造高质感、低噪音、适合深度阅读与长文编辑的研究工作台，避免粗糙的通用管理后台样式。
- **首次引导 / 导入页**：左侧分步导入面板（本人姓名/别名、个人文稿文件夹/文件、RSS OPML、粘贴链接、书/Skill、M2 平台状态占位）；右侧实时展示后台并行进度与三份可编辑草案（支持点击每条归纳直接弹窗/分屏定位到原始发言段落）。
- **工作区 1 · 今日阅读**：主列展示推荐卡片（标题、来源、日期、星级、关联问题、一句话理由、集群折叠来源、快捷改星/表态/减少类似/发起讨论）；右侧边栏展示待审观点计数、到期预测提醒与来源同步异常条。点击任意文章打开**并排阅读视图**（左原文/右关联专题或笔记，支持锚点高亮跳转）。
- **工作区 2 · 我的 Wiki**：左侧目录树 + 全文检索；主区域支持阅读模式、**CodeMirror 6 内嵌 Markdown 编辑器**、**新旧观点/历史版本并排 Diff 视图**；选中任意句子可右键/工具栏一键「送审为个人观点」。
- **工作区 3 · 讨论与创作**：左侧会话列表与上下文选择器（挂载指定专题、原始文档或某个观点版本）；中间流式 Pi 对话；右侧作品与 Skill 面板（选择演讲 PPT / 博客 / 社媒 Skill，参数表单，生成后直接编辑 Markdown 并一键重新导出/下载 PPTX，查看引用的观点版本链与受影响旧作品）。
- **全局任务与日志抽屉**：顶部状态栏显示后台在线状态、运行中任务数与异常角标；点开可按 `job_id`、来源、模块、日志级别筛选调试日志，并临时切换单模块 `DEBUG`。

---

## 7. 调度、恢复、可观测性与 Linux / Docker 运行

### 7.1 调度与断电/重启恢复

- **Linux 原生常驻**：提供 `doraku service install | uninstall | start | stop | status | doctor`，在支持 systemd 的 Linux 生成 `~/.config/systemd/user/doraku.service`（`Restart=on-failure`，调用 `scripts/doraku-ctl.sh` 注入 `3rd/runtime/` 路径）；在无 systemd 的轻量 Linux 环境中自动回退为 PID 文件托管的后台守护模式。
- **macOS 通过 Docker 访问与持久化**：提供 `Dockerfile` 与 `docker-compose.yml`（`restart: unless-stopped`，`ports: ["127.0.0.1:7788:7788"]`，挂载宿主机 Vault 目录到 `/data/vault`、私密运行目录到 `/data/runtime`），关闭浏览器或重启/升级镜像后，所有资料、手工评分、已批准观点、同步游标与未完成任务完整保留并继续运行。
- **休眠/停机补跑**：守护进程每 60 秒检查一次 `schedules` 表的 `next_run_at`（按配置时区）；若设备休眠或容器停机错过每日计划时间，恢复启动后检测到 `now >= next_run_at` 立即触发补跑，并对同一 `source_id` 合并未完成的重复调度。
- **阶段检查点**：每个任务项记录阶段状态 `discovered → fetched → converted → rated → compiled`，阶段完成才落库推进；进程异常退出重启后，扫描状态为 `running` 的任务自动重置为 `queued` 并从最后已完成阶段续跑。
- **优雅降级**：单个采集插件失效仅标记该来源告警，不影响其余来源；`Pi Agent` 或模型 API 不可用时，检索、阅读、改星、手工编辑与历史已导出的 PPTX 下载全部正常工作，重导 PPTX 则清晰提示 Pi/模型不可用并保留修改后的 Markdown 源稿。

### 7.2 调试日志与隐私脱敏

- **双日志严格分离**：`wiki/log.md` 仅记录人类可读的知识演进事件（格式对齐 Karpathy 约定：`## [YYYY-MM-DD HH:MM] <event> | <title>`）；技术调试写入 `runtime/logs/doraku-YYYY-MM-DD.jsonl` 并镜像到标准输出。
- **结构化字段**：每条日志包含 `ts`、`level`、`module`、`plugin_id`、`job_id`、`item_id`、`session_id`、`phase`、`duration_ms`、`retry`、`error_kind`、`msg`、`detail`，保证能按一次任务编号串起抓取→转换→评分→编译→导出的全链路。
- **轮转与保留**：单文件超 20MB 或跨日轮转，默认保留 14 天（可配置）。
- **强制脱敏过滤器**：所有日志在落盘前统一经过正则+键名脱敏器，屏蔽 `Authorization`、`Cookie`、`*_TOKEN`、`*_KEY`、`api_key` 等字段；默认只记录文档 ID、标题与统计元数据，**绝不记录私人正文与聊天正文**。

---

## 8. 第一阶段（M1）端到端验收矩阵

验收基于真实语料 `test/rss.opml`、`test/personal/{caifang,speech,think}` 与真实环境变量（`DEEPSEEK_TOKEN`、`CLAUDE_TOKEN`/`GPT_TOKEN`），对照 `docs/design.md` 第 8 节：

| 验收项 | M1 通过条件（可观察） |
| --- | --- |
| `3rd/` 隔离与环境装配 | 在 Linux 运行 `scripts/setup-3rd.sh` 后，所有依赖均在 `3rd/runtime/` 内，系统全局无新增包；`git status` 确认 `3rd/` 与 `test/` 完全被忽略 |
| 首次导入与冷启动 | 导入 `test/personal/` 下跨年份演讲+采访及 `test/rss.opml`；WebGUI 实时见进度，未全完成前即可打开已入库材料；生成三份可编辑草案，每条方法归纳均可点击定位回本人访谈/演讲原话（且未把主持人提问误当本人观点） |
| 去重与断点续传 | 同一篇文章通过 RSS 与手工上传重复进入仅生成 1 条主记录且保留两条 `discoveries`；人为制造单条抓取失败或中断守护进程，重启后独立续抓、已入库不重复 |
| 星级与立场解耦 | 给一篇反对个人立场的文章打 5 星并进入今日推荐；重跑批处理后人工 5 星保持不变，`stance` 独立可查且未改动 `wiki/me/` |
| Wiki 增量维护 | 新增材料仅更新受影响 `wiki/topics/` 页面，段落可点击回溯出处；已确认观点收到修订提案时展示旧/新句对照，原版保留 |
| 提案审批与预测复盘 | 在 Pi 聊天或提案列表改写并批准观点，生成 `v2` 并写入 `wiki/me/`；构造一条到期预测可按事先记录的指标完成复盘 |
| 创作与 PPTX 重导 | 导入 `PPT写作风格指导方针与结构规范.md` 作为写作 Skill，通过 Pi Agent + Skill 从获批观点交互生成 5 页 PPT 源稿、配套讲稿、真实 `deck.pptx` 及一篇博客；在内嵌编辑器修改逐页 Markdown 后，通过 Pi + Skill 重新导出新版 `deck.pptx` 且引文与观点版本链完整；修改该观点为 `v3` 后可查出受影响的旧作品 |
| Linux 守护进程与 Docker 访问 | 在 Linux 后台（原生与 Docker 容器两种形态）启动后关闭浏览器与终端，已提交任务仍在后台完成；macOS 经 Docker 映射端口访问 WebGUI、聊天与 PPTX 下载畅通；重启或重建容器及模拟停机错过定时点后，资料、手工评分、已批准观点与游标完整保留并自动补跑 |
| 调试日志与脱敏 | 模拟一次抓取失败与一次 PPTX 导出失败，通过 `job_id` 在 WebGUI 日志抽屉定位模块、阶段与错误；验证日志不含任何 Token、Cookie 或私人正文；含中文与空格的 Vault 路径全链路通过 |
| M2/M3 诚实边界 | 未启用的 5 个社媒收藏源在界面如实显示待接入状态，粘贴链接与上传走通全流程；`/api/v1/widgets/cards` 返回规范快照供 M3 直接复用 |

---

## 9. 明确留给实现者的自由度

以下细节不在架构层锁死，实现者在编写计划与编码时可自主选择最简洁、稳健的方案：

1. **Python 具体工具库选型**：例如 HTTP 客户端（`httpx`）、OPML/RSS 解析（`feedparser` + `xml.etree`）、HTML 转 Markdown（`trafilatura` + `markdownify`）、PDF/EPUB 解析（`pymupdf`/`pypdf`、`ebooklib`）、Schema 校验（`pydantic` v2）的精确版本与封装风格。
2. **WebGUI 工程组件选型**：在遵循 `gemini-frontend-design` 产出的视觉与交互设计的前提下，实现者可自主选定 React 内部状态管理、CodeMirror 6 扩展包与 Diff 组件库。
3. **LLM Prompt 具体措辞与分块策略**：长文分段大小、冷启动分批汇总的 map-reduce 策略、评分 Profile 的默认权重参数（需把 Prompt 与 Profile 外置为独立模板文件，方便实测调优）。
4. **内置 `speech-ppt` Skill 的实现细节**：可自主决定 Skill 内附带哪些辅助脚本（例如 `python-pptx` 绘图/排版工具函数或图表生成 helper）以帮助 Pi Agent 稳定产出美观、兼容 Linux/Docker 开源中文字体（Noto Sans CJK）的 `.pptx`，前提是不锁死单一固定母版，允许通过对话与编辑 Skill 自由调整版式。
5. **单元测试与集成测试组织方式**：离线测试使用 Mock LLM / 本地 fixture，真实端到端冒烟测试通过独立标志（如 `pytest -m live`）显式触发，避免日常单测消耗 Token。

---

## 10. 尚待本轮最终确认的默认暂定项

以下几项我已按最佳实践写进本设计，标明为「我的暂定决策」，审阅时如有异议请直接指出，我会按你的要求调整：

- **默认网络与安全边界**：原生 Linux 默认绑 `127.0.0.1:7788`；Docker 容器内 `DORAKU_HOST=0.0.0.0` 并通过 compose 仅映射到 macOS 宿主机 `127.0.0.1:7788:7788`，接口加本地随机 Bearer Token 防本机网页跨站触发。
- **默认目录位置**：原生 Linux 默认 Vault 在 `~/doraku-vault/`、私密运行态在 `~/.local/share/doraku/`；Docker 容器内统一挂载 `/data/vault` 与 `/data/runtime`（均支持中文与空格宿主机路径覆盖）。
- **默认强模型与冷启动配额**：Pi Agent 默认选 `claude-sonnet-5-5`（可在 WebGUI 一键切 `claude-opus-5-5` / `gpt-6.2-sol`）；OPML 冷启动默认回溯 7 天、单源最多 10 条、单域名并发 ≤ 2、每批 10–20 条合并初筛、首轮精读上限 30–50 条（均可在配置调整，防止 115 个源首次暴冲限流或烧过多 Token）。
- **Pi 两层隔离与零污染锚点**：Pi 对话会话对 Vault（`raw/`、`wiki/me/`、`wiki/topics/`）保持严格只读，但允许在当前会话的 `runtime/staging/<session_id>/` 内运行 Skill 脚本交互生成 PPTX 与草稿，再经 Python 校验原子写入 `works/` 或 `wiki/me/`；`raw/` 保持无注释清爽 Markdown，段落与说话人定位存入 SQLite `doc_blocks`；手工或外部编辑 `wiki/me/` 自动保留 `.history/` 快照与版本链。
- **测试语料处理**：M1 实测验收时，`test/personal/caifang/` 与 `speech/` 作为冷启动输入生成三草案，`test/personal/think/` 中已有文档可作为手工上传的已有笔记与写作 Skill（如 PPT 规范）验证导入与复用，不硬编码跳过冷启动归纳。
- **中文检索方案**：SQLite FTS5 采用内置 `trigram` 分词器（3 字符起匹配，极短 1–2 字词自动回退 `LIKE` 子串检索），免引入额外中文分词大词典依赖。
