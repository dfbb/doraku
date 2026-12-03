# Doraku `--reinit`、首次启动 Wizard、Agent-Reach 登录与双泳道断点续传设计文档

- **日期**：2026-12-03
- **状态**：已批准（2026-12-03）
- **关联基线**：Doraku `main` (`e26b4ea`)

---

## 1. 意图与目标

### 1.1 背景与问题

当前 Doraku 虽然已跑通 M1–M3 全链路，但在真实初次部署和重新同步时仍有五个核心体验与架构断层：

1. **缺少干净的重新初始化入口**：调试或切换抓取策略后，历史抓取数据、游标与旧编译产物需要手工清表删文件。
2. **首次启动缺少引导式闭环**：打开 WebGUI 直接落入空的「今日阅读」，个人目录只能手工挑文件上传，OPML、Cookie 与社媒未登录处理分散在同一长页里。
3. **冷启动草案时序不合理**：`methodology.md`、`worldview.md` 和 `focus.md` 绑在同一次冷启动任务里，无法在导入个人文档后先沉淀方法论/世界观、抓完媒体后再结合外部信号归纳当前关注。
4. **任务全串行且无独立进度视图**：`JobRunner` 使用单锁串行，Wiki 编译逐篇逐专题串行；用户无法直观分辨「抓取进度」和「编译进度」。
5. **重启后未真正自动续跑**：`recover_interrupted_jobs()` 仅把 `running` 置回 `queued`，守护进程启动后需等下一次 60s 调度循环，且多阶段编排缺少统一检查点与自动恢复。

### 1.2 核心目标

- **RSS 仅全量抓标题、点击才入库（核心约束）**：所有 RSS 订阅同步（含 Wizard 首次抓取、每日定时 `daily_rss` 与手动同步）一律**全量抓取各启用 Feed XML 中的全部文章标题与元数据**，仅写入轻量索引表 `rss_entries`，**绝不自动抓取正文、不写 `vault/raw/rss/`、不入库 `documents`、不触发自动编译**；仅当用户在「今日阅读」中**点击某篇 RSS 标题**时，才按需抓取正文、本地化图片、格式化排版并入库 `documents` 与 Vault，随后异步触发该单篇的评分与 Wiki 增量编译。
- **启动器 `--reinit` 参数**：支持 `doraku serve --reinit`（及 `doraku-ctl.sh serve --reinit`、`doraku service start --reinit`），清空所有历史抓取与编译产物并重置首次引导状态，**严格保留**配置文件（`config.yaml` / `owner_names` / 模型配置 / `personal_docs_dir`）与 Cookie 凭据（`runtime/state/cookies/`）。
- **首次启动三步 Wizard + 同源重构「导入与引导」页**：
  - 第 1 步：指定宿主机本地个人文档目录（支持预览与递归自动导入，并维护本人姓名/别名）→ 后台立即用 LLM 归纳 **方法论** 与 **世界观** 草案。
  - 第 2 步：上传 RSS OPML 文件。
  - 第 3 步：上传 Netscape `cookies.txt`、勾选需要同步的社媒平台，未登录平台在当前页面直接通过 **Agent-Reach** 完成登录并同步登录态。
  - 启动抓取后，媒体抓取完毕自动由 LLM 归纳 **当前关注**（`wiki/me/focus.md`）草案。
- **新增顶级「运行进度」Tab（`/progress`）**：采用平放的横向柱状进度条分别展示 **抓取进度** 与 **编译进度**（及各渠道与子阶段明细），展示持久化检查点并支持单条重试与一键断点恢复。
- **除抓取外全面并行 + 全程 Checkpoint 自动恢复**：抓取泳道保持 `concurrency=1` 限速串行防风控；导入解析、方法论/世界观归纳、文档评分、事实抽取、当前关注归纳与多专题 Wiki 编译均并发执行（默认 4 路 `Semaphore(4)`），且抓取与编译流水线重叠推进。每步每个条目落盘 checkpoint，守护进程重启后自动恢复未完成流水线。

### 1.3 非目标与反目标

- **非目标**：不绕过任何平台的验证码、反爬校验或登录风控（登录一律由用户在 Agent-Reach 专用浏览器中亲自操作）；不在 WebGUI 中用 `<iframe>` 嵌入第三方登录页；不改变桌面 Widget 纯 Python 3.12 stdlib 约束。
- **反目标（绝对不可发生）**：
  - `--reinit` 误删 `config.yaml`、`runtime/state/cookies/`、用户原始文档目录、`vault/skills/` 或用户已创作的 `vault/works/`。
  - `methodology.md` 与 `worldview.md` 混入主持人提问或第三方外部文章作为“本人观点”。
  - 同平台并发高频抓取触发知乎/微博/X 封禁或 429 限流。
  - 守护进程中断重启后丢失进度、重复抓取已入库条目或重复调用 LLM 处理已抽取文档。
  - 任何 Cookie 原值或 API Token 写入日志、SQLite 检查点明细或前端响应。

### 1.4 硬约束

- 后台守护进程、CLI 与 `3rd/runtime/` 仅支持 Linux（原生 Linux 或 Docker 容器）；macOS 通过 `127.0.0.1:7788` 访问 WebGUI。
- `Agent-Reach` 严格从 `3rd/refs/Agent-Reach` 运行，隔离状态目录 `HOME=3rd/runtime/agent-reach-home`。
- `3rd/`、`test/`、`dist/` 保持 `.gitignore`。
- WebGUI 延续现有暖色编辑部视觉体系（`tokens.css`），不引入重型图表库。

---

## 2. 架构方案对比与选型

### 备选方案

- **方案 A（已选定）：双泳道流水线协调器（Crawl 串行 + Compute 并行）+ `pipeline_runs` / `pipeline_checkpoints` 持久化表**
  - 在现有 `JobRunner` / `job_phases` 之上新增 `PipelineOrchestrator`（`src/doraku/daemon/pipeline.py`），将执行拆分为两条独立泳道：
    - **抓取泳道（Crawl Lane，`concurrency=1`）**：按顺序依次抓取 RSS 与勾选的社媒平台，逐条落盘图片本地化与文档入库，每完成一篇即投递到编译队列并持久化 `crawl` checkpoint。
    - **计算/编译泳道（Compute Lane，`Semaphore(4)`）**：与抓取泳道重叠运行，并行执行个人目录导入、方法论+世界观归纳、已入库文档的并发评分与事实抽取；待抓取泳道完成后自动触发 `focus.md` 归纳，并并发编译所有受影响的专题 Wiki 页面。
  - **优势**：真正实现“除抓取外全面并行”（边抓边编），「抓取 / 编译」双柱状进度条与检查点直接由同一张持久化状态表驱动，守护进程重启后可无歧义恢复。
  - **权衡**：新增一个协调器模块与两张轻量 SQLite 表。

- **方案 B（未采用）：复用现有 `JobRunner` 拆分为 5 个独立串行 Job + 单 Job 内并发**
  - 数据库改动略小，但抓取与编译无法重叠推进，双柱状进度条与断点恢复需跨多条 `jobs` 记录拼接状态，鲁棒性明显弱于方案 A。

---

## 3. 模块详细设计

### 3.1 启动器 `--reinit`（CLI 与清理器）

#### 入口支持

- `doraku serve [--host ...] [--port ...] [--reinit]`
- `bash scripts/doraku-ctl.sh serve --reinit`（透传 `$@`，天然支持）
- `doraku service start [--reinit]`（通过 PID 模式传给 `serve --reinit`，或在启动前直接执行 `reinit_workspace(cfg)` 再启动服务，避免 systemd 单元把 `--reinit` 固化进 `Restart=on-failure` 导致意外重复清空！）

> **关键安全设计**：`service start --reinit` 在拉起后台进程**之前**一次性执行 `reinit_workspace(cfg)`，而不是把 `--reinit` 写入 systemd `ExecStart`；前台 `doraku serve --reinit` 在 `create_app` 启动前一次性执行 `reinit_workspace(cfg)`。两者均先获取 `StorageCoordinator.acquire_process_lock()`，若已有其他守护进程正在运行则立即报错退出，绝不破坏运行中的库。

#### `reinit_workspace(cfg: DorakuConfig) -> dict[str, Any]` 清空与保留边界

| 类别 | 路径 / SQLite 表 | 行为 |
| :--- | :--- | :--- |
| **严格保留** | `runtime/config.yaml`（含 `owner_names`、`personal_docs_dir`、LLM 配置） | 保留不动 |
| **严格保留** | `runtime/state/cookies/`（全部已导入及 Agent-Reach 同步的 `0600` Cookie 文件） | 保留不动 |
| **严格保留** | `vault/skills/`（内置与用户技能）、`vault/works/`（已创作 PPTX/文章）、`vault/wiki/me/viewpoints/`（已沉淀个人观点） | 保留不动 |
| **严格保留** | SQLite：`plugins_state`、`viewpoints`、`viewpoint_versions`、`works`、`work_citations`、`chat_sessions`、`chat_messages`、`schedules` | 保留业务资产（仅重置 `schedules.last_run_at=NULL, next_run_at=NULL`） |
| **清空重建** | `vault/raw/web/`, `raw/rss/`, `raw/books/`, `raw/uploads/`, `raw/personal/`, `raw/assets/` | 清空目录内容并保留空目录 |
| **清空重建** | `vault/wiki/me/methodology.md`, `worldview.md`, `focus.md`, `vault/wiki/me/predictions/`, `vault/wiki/topics/`, `vault/wiki/proposals/`, `vault/wiki/index.md`, `vault/wiki/log.md` | 删除旧草案与外部编译产物，保留 `wiki/me/viewpoints/` |
| **清空重建** | SQLite：`documents`, `document_versions`, `doc_blocks`, `discoveries`, `rss_entries`, `ratings`, `daily_recommendations`, `user_feedback`, `evidence_clusters`, `page_links`, `proposals`, `predictions`, `extraction_snapshots`, `source_cursors`, `jobs`, `job_items`, `job_phases`, `pipeline_runs`, `pipeline_checkpoints`, `search_fts`；以及 `wiki_pages` / `file_sync_stamps` 中非 `skills/%` 且非 `wiki/me/viewpoints/%` 的记录 | 精确清空抓取/编译记录与 RSS 标题索引，同时保留 `skills/` 与 `viewpoints/` 索引一致性并重建 `search_fts` / `wiki/index.md` |
| **重置状态** | `sources` 表 | 删除 `plugin_id = 'rss'` 的订阅行；保留社媒插件行并重置 `health_status='unknown'`, `last_error=''`, `last_synced_at=NULL` |
| **重置引导** | `app_state` 表 | 设置 `wizard_completed = '0'`、`wizard_step = '1'` |

> **说明（设计决策）**：`personal_docs_dir` 仅读取用户指定的外部目录（例如 `/Sites/doraku/test/personal`），绝不修改或删除用户原始目录中的任何文件；`--reinit` 清空的只是历史抓取、Vault 副本与编译产物，并刻意保留 `works/`、`viewpoints/`、`chat_sessions` 与 `skills/` 防止破坏用户长期创作资产与外键引用。

---

### 3.2 首次启动 3 步 Wizard 与重构「导入与引导」页

#### 首次启动判定与状态持久化

在 SQLite 新增轻量表 `app_state(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)`，存储：
- `wizard_completed`: `'0'` 或 `'1'`（老库升级自动判定：若表无此键且 `documents` 行数 > 0 或 `wiki/me/methodology.md` 已存在，则自动初始化为 `'1'`，避免干扰已有用户；全新库或 `--reinit` 后为 `'0'`）。
- `wizard_step`: `'1' | '2' | '3'`。
- `DorakuConfig` 新增可选字段 `personal_docs_dir: str = ""`（持久化至 `config.yaml`，`--reinit` 后保留路径便于快速重跑）。

前端启动行为（`web/src/App.tsx`）：
- 挂载时并行请求 `/api/v1/health` 与 `/api/v1/onboarding/wizard`。
- 若 `wizard_completed === false` 且 URL 不含显式深链（`?doc=`、`?proposal=`、`/progress`），自动进入 3 步 **Wizard 模式**（保留顶栏健康态与「跳过进入工作区」按钮）。
- 完成第 3 步点击「启动抓取与编译」时，后端置 `wizard_completed = '1'`，前端自动跳转至新的顶级 Tab **「运行进度」**（`/progress`）。
- 后续点击顶栏 **「导入与引导」** Tab 时，复用同一套三步组件（`OnboardingWizardFlow`），支持自由切换任意步骤重新导入目录、补传 OPML、增删社媒或编辑确认三份个人草案。

#### 三步流程详情

**第 1 步：指定初始个人文档目录（递归上传/导入 + 自动归纳方法论与世界观）**
- **定位说明（严格区分 Vault/Wiki 目录）**：此处指定的目录**仅作为只读导入源目录**用于递归扫描/上传个人演讲、采访与思考文稿，绝不作为 `vault_dir` 或 Wiki 存储目录，也绝不修改原目录内任何文件。
- 表单包含：
  - **本人姓名与别名**（`owner_names`，用于 Markdown 访谈稿严格区分本人与主持人）。
  - **两种递归目录导入方式并存**：
    1. **浏览器选择文件夹递归上传**（`<input type="file" webkitdirectory multiple />`，支持从 macOS 浏览器跨网/Docker 递归上传整个文件夹并保留相对子目录名以便自动识别 `caifang/`、`speech/`、`think/`）。
    2. **宿主机本地目录路径递归导入**（`personal_docs_dir` 路径输入框 + 「扫描目录」预览 + 「导入目录」按钮，Linux 本机零拷贝直读）。
  - 折叠区保留原有的「手动拖拽上传单个/多个文件」与「作为创作 Skill 导入」能力作为补充。
- 后端接口：
  - `POST /api/v1/onboarding/personal-dir/preview`：校验宿主机目录存在且可读，递归扫描支持扩展名（`.md`, `.markdown`, `.txt`, `.pdf`, `.epub`），自动忽略隐藏目录（`.*`）、`node_modules`、`__pycache__` 及符号链接逃逸，返回总文件数、分类统计（采访/演讲/笔记/书籍）与前 50 个相对路径预览。
  - **目录导入的 `is_self` 与发言人隔离规则（已确认）**：
    - 个人目录中的全部文件均视为用户本人资料（`is_self=True`；第三方参考书走手动外部上传且不勾选 `is_self`）。
    - 所有采访/访谈均为 Markdown/文本格式，`.md`/`.markdown`/`.txt` 沿用 `import_personal_file`（根据相对路径子目录 `caifang`/`interview` 或文件名含「采访/访谈」按 `owner_names` 严格剥离主持人台词）；无需处理 `.srt`/`.vtt` 字幕发言人分离。
    - `.pdf`/`.epub` 走 `import_uploaded_file(..., is_self=True)`，所有页/章块标 `speaker_role='self'`。
  - `POST /api/v1/onboarding/personal-dir/import`：支持宿主机路径递归导入（保存 `owner_names` 与 `personal_docs_dir` 仅作下次导入快捷路径）；`POST /api/v1/onboarding/personal-dir/upload` 支持浏览器 `webkitdirectory` 批量递归上传（保留 `relative_paths` 暂存到 `runtime/staging/personal_upload_<run_id>/` 后走同一并发导入与检查点流程）。两者均创建/复用 `kind='onboarding'` `pipeline_run`，在 Compute 泳道以 `Semaphore(4)` 并行导入（每文件落 checkpoint `stage="import_personal"`），导入完成后立即自动触发 **阶段 A：`synthesize_personal_core_drafts`** 生成 `wiki/me/methodology.md` 与 `wiki/me/worldview.md`；阶段 A 完成后若用户尚未点第 3 步，该 Run 置为 `status='awaiting_media'`，等待第 3 步衔接。前端显示实时导入与归纳状态，并允许用户直接进入第 2 步而无需死等 LLM 结束。

**第 2 步：上传 RSS OPML**
- 拖拽或选择 `.opml` / `.xml` 文件调用 `POST /api/v1/onboarding/opml`，展示新增/去重订阅源数量与已导入的 RSS 列表预览（新增 `GET /api/v1/onboarding/rss-sources` 返回当前 RSS 源清单与总数）。
- 保留「跳过（暂不订阅 RSS）」与折叠式单链接抓取入口。

**第 3 步：上传 Cookie、勾选社媒与 Agent-Reach 页内登录**
- 上半区：**一键导入 Netscape `cookies.txt`**（沿用 `POST /api/v1/credentials/cookies/upload`），导入后立即刷新全部 5 个社媒的登录态。
- 主体区：**社媒同步勾选与状态卡片**（`zhihu`、`weibo`、`x`、`youtube`、`hackernews`，另含 `rss` 与 `active_search` 开关）：
  - 每张卡片展示：勾选同步复选框（`PATCH /api/v1/plugins/{id}`）、登录态徽章（`已登录 · N 条有效 Cookie` / `未登录` / `已过期`）、平台可选配置（知乎收藏夹 ID、YouTube 播放列表 ID、HN 用户名）。
  - **未登录/已过期平台在当前页直接通过 Agent-Reach 登录（统一非阻塞机制，设计决策）**：
    - 按钮 1：**「使用 Agent-Reach 登录」** → `POST /api/v1/credentials/agent-reach/{platform}/login`
      - **统一浏览器路径 + 预检防阻塞**：不调用可能触发联网安装 OpenCLI/下载 200MB 浏览器并同步卡死 90 秒的 `manage.add()`；而是统一先预检 `DISPLAY`/`WAYLAND_DISPLAY` 与 Agent-Reach 可用浏览器（`agent_reach.runtime.browser.chrome_binary()`）。若缺图形界面返回 `status="display_unavailable"`，若缺浏览器返回 `status="setup_required"` 并附一键安装命令指引；检查通过后在**后台异步任务**中调用 `agent_reach.runtime.browser.start(login_url)`（隔离 `HOME=3rd/runtime/agent-reach-home`）拉起 Agent-Reach 专用浏览器打开目标登录页，HTTP 接口立即返回 `{ok: true, status: "launching", platform, opened_url}`：
        - `x`: `https://x.com/i/flow/login`
        - `zhihu`: `https://www.zhihu.com/signin`
        - `weibo`: `https://weibo.com/newlogin`
        - `youtube`: `https://accounts.google.com/ServiceLogin?service=youtube`
        - `hackernews`: `https://news.ycombinator.com/login`
    - 按钮 2：**「已完成登录，同步 Cookie」** → `POST /api/v1/credentials/agent-reach/{platform}/sync`
      - 优先通过 `agent_reach.runtime.cdp.call("Storage.getCookies")` 读取当前运行中的 Agent-Reach 浏览器 Cookie；若用户登录完已关闭浏览器窗口导致 CDP 返回 `None`，自动回退读取 Agent-Reach watcher 落盘的 `0600` 快照 `~/.agent-reach/browser/session.json`（位于 `3rd/runtime/agent-reach-home/.agent-reach/browser/session.json`）。
      - 仅筛选属于目标平台域名集合（`PLATFORM_DOMAINS[platform]`）且未过期的 Cookie，调用新增的 `CookieStore.import_cdp_cookies(platform, cookies)` 写入 `0600` 凭据库，随即执行 `registry.diagnose(platform)` 刷新状态。
      - 严格脱敏：Cookie 原值仅在内存与 `0600` 文件间流转，绝不写入日志或 HTTP 响应。
- 底部主按钮：**「完成引导并启动抓取与编译」** → 调用 `POST /api/v1/pipeline/start`（传入勾选的 `sources` 与 `mark_wizard_completed=true`），立即跳转到 `/progress` 顶级 Tab。注：页面上的 `active_search` 开关仅持久化插件启用状态供后续定时/手动主动搜索使用，不阻塞首次媒体抓取与 `focus.md` 生成。

---

### 3.3 两段式个人基础档案草案生成（`src/doraku/llm/cold_start.py`）

将原有 `run_cold_start_synthesis` 拆分为两个独立阶段函数，同时保留 `run_cold_start_synthesis` 作为向后兼容的组合入口（先调阶段 A，再调阶段 B）：

1. **阶段 A：`synthesize_personal_core_drafts(coord, router)`**（个人目录导入后立即执行）
   - 仅查询 `is_self = 1` 且 `(speaker_role = 'self' OR (source_type != 'personal_interview' AND speaker_role IS NULL))` 的本人发言块。
   - 沿用 4 路并行 Map（`SelfMapExtract`）+ Reduce（`PersonalCoreOutput`: `methodology_md`, `worldview_md`），写入 `wiki/me/methodology.md` 与 `wiki/me/worldview.md`（`status: draft`，`validate_refs=True` 强制核验每条 `[[doc_id@vN#block_id]]` 引文）。
   - 若 0 条本人块，则安全生成可手工编辑的初始草案（不抛出 `ValueError`），明确提示未导入个人文稿或访谈姓名未匹配。

2. **阶段 B：`synthesize_current_focus_draft(coord, router)`**（媒体抓取完成后自动触发）
   - 输入综合两类证据：
     - **外部抓取媒体信号**：本次/近期抓取入库的 `is_self = 0` 文档标题、平台频道（`zhihu`/`weibo`/`x`/`youtube`/`hackernews`/`rss`）、收藏夹/点赞备注（`collector_note`）与前段摘要（按最近与高分排序，控制上下文预算在 12,000 字符内），加上已启用的 RSS 订阅源名称。
     - **个人背景锚点**：若 `wiki/me/methodology.md` 与 `wiki/me/worldview.md` 已生成，附带其精简摘要作为视角校准（同时在 prompt 中明确区分“本人方法论背景”与“近期抓取关注线索”）。
   - 调用 LLM（`CurrentFocusOutput`: `focus_long_term`, `focus_current`, `focus_occasional`, `focus_paused`），生成结构化四象限 `wiki/me/focus.md`（`status: active_draft`，frontmatter 含 `buckets` 与 `generated_from` 统计）。
   - 若外部抓取和个人文稿均为空，安全生成可编辑初始草案，不失败。

---

### 3.4 双泳道 `PipelineOrchestrator`、并行编译与断点自动恢复

#### 新增 SQLite 表（`src/doraku/storage/db.py`）

```sql
CREATE TABLE IF NOT EXISTS rss_entries (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    author TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    summary TEXT NOT NULL DEFAULT '',
    ingested_doc_id TEXT,                     -- NULL 表示仅索引标题未入库；用户点击后写入 doc_id
    status TEXT NOT NULL DEFAULT 'listed',    -- 'listed' | 'ingested' | 'dismissed'
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rss_entries_published ON rss_entries(status, published_at DESC, discovered_at DESC);

CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                       -- 'onboarding' | 'sync_and_compile'
    status TEXT NOT NULL,                     -- 'running' | 'awaiting_media' | 'paused' | 'completed' | 'completed_with_errors' | 'failed'
    config_json TEXT NOT NULL DEFAULT '{}',   -- {"personal_docs_dir": ..., "sources": [...], "auto_resumed": false}
    crawl_total INTEGER NOT NULL DEFAULT 0,
    crawl_done INTEGER NOT NULL DEFAULT 0,
    crawl_failed INTEGER NOT NULL DEFAULT 0,
    compile_total INTEGER NOT NULL DEFAULT 0,
    compile_done INTEGER NOT NULL DEFAULT 0,
    compile_failed INTEGER NOT NULL DEFAULT 0,
    current_stage TEXT NOT NULL DEFAULT '',
    error_msg TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_checkpoints (
    run_id TEXT NOT NULL,
    lane TEXT NOT NULL,                       -- 'import' | 'crawl' | 'compile' | 'draft'
    stage TEXT NOT NULL,                      -- 'import_personal' | 'draft_me_core' | 'crawl_list' | 'crawl_item' | 'draft_focus' | 'rate' | 'extract' | 'compile_topic' | 'digest'
    item_key TEXT NOT NULL,                   -- 相对路径 / "<source>:<external_id>" / "<doc_id>" / "<topic_slug>"
    source_id TEXT NOT NULL DEFAULT '',       -- 'personal' | 'rss' | 'zhihu' | 'weibo' | 'x' | 'youtube' | 'hackernews' | ''
    status TEXT NOT NULL,                     -- 'pending' | 'running' | 'done' | 'failed' | 'skipped'
    detail_json TEXT NOT NULL DEFAULT '{}',   -- {"doc_id": "...", "title": "...", "item_ref": {...}}
    error_msg TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, stage, item_key),
    FOREIGN KEY (run_id) REFERENCES pipeline_runs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pipeline_cp_run_lane ON pipeline_checkpoints(run_id, lane, status);
```

#### 双泳道并行与串行边界（含全局抓取互斥与 Run 生命周期契约）

```text
[Step 1 触发 -> 创建/复用 onboarding Run]
  ├── Import (4 路并行 Semaphore(4)) ──> checkpoint(import_personal)
  └── 完成后立即 -> 阶段 A LLM 归纳方法论 + 世界观 (内部 4 路并行) ──> checkpoint(draft_me_core)
        (若 Step 3 尚未触发，Run 暂存为 status='awaiting_media')

[Step 3 触发 / 恢复 -> 衔接同一 onboarding Run，或新建 sync_and_compile Run]
  ├── 泳道 1：Crawl 抓取泳道 (严格串行 concurrency=1，持有全局 crawl_lock)
  │     按顺序遍历所选渠道 (rss -> zhihu -> weibo -> x -> youtube -> hackernews)
  │       0) RSS 渠道（仅全量抓标题，绝不入库 documents）：
  │          逐源串行拉取所有启用 RSS Feed XML（不截断条数、不限 7 天窗口），
  │          将全部标题/链接/发布时间写入 `rss_entries` 表，不抓取正文、不写 Vault、不推入 compile_queue；
  │          每个 RSS 源完成后落 checkpoint(crawl_item, source_id='rss', item_key='rss_feed:<src_id>')。
  │       1) 社媒渠道（zhihu / weibo / x / youtube / hackernews）：
  │          list_new_items (若 crawl_list:<source> 已 done 则直接从 checkpoint 恢复待抓清单；
  │          单社媒默认上限 bookmark_max_per_source=50 条，支持参数覆盖；
  │          待提交 next_cursor 暂存在 crawl_list:<source>.detail_json 中)
  │       2) 社媒逐条串行 fetch_item_content + localize_markdown_images + ingest_document
  │       3) 每完成 1 条社媒：写 checkpoint(crawl_item=done, doc_id) + 立即放入 compile_queue
  │       4) 当某渠道全部 crawl_item 均为 done 且未截断时，正式提交 source_cursors
  │       5) 全部渠道抓完：await stage_a_done_event -> 触发阶段 B LLM 归纳 focus.md (checkpoint: draft_focus)
  │
  └── 泳道 2：Compile 编译泳道 (4 路并行 Semaphore(4)，与 Crawl 同时启动，仅编译 is_self=0 外部抓取文档)
        1) 消费 compile_queue（以及重启恢复时所有待编译的已入库外部 doc_id）
        2) 单文档并发执行：
             - rate_document (checkpoint: rate:<doc_id>)
             - extract_document_for_wiki (checkpoint: extract:<doc_id>，复用 extraction_snapshots 缓存)
        3) 待 Crawl 结束且所有 extract 完成后：
             - 收集全部受影响专题 slug，以 Semaphore(4) 并行编译各专题 Wiki 页面 (checkpoint: compile_topic:<slug>)
             - 串行收尾：coord.rebuild_index_md() + build_daily_recommendations() + generate_proposals_for_documents() (checkpoint: digest:today)
```

#### 与现有 `JobRunner` / `DaemonScheduler` 的边界与互斥（设计决策）

1. **全局共享 `crawl_lock: asyncio.Lock`**：挂载在 `DorakuContainer` 上，`PipelineOrchestrator` 的抓取泳道与现有 `JobRunner` 中所有抓取 handler（`daily_rss`、`daily_bookmarks`、`sync_source`、`onboarding_cold_start`）均必须先获取同一把 `crawl_lock`，确保绝不出现定时任务/单源同步与流水线同时抓取同一平台。
2. **职责分工**：向导启动与「运行进度」页一键同步/恢复走 `PipelineOrchestrator`；现有 `DaemonScheduler` 定时任务、`POST /api/v1/sources/{id}/sync` 与 `POST /api/v1/onboarding/start` 保留原有 `JobRunner` 入口以 100% 兼容已有接口与测试；`/api/v1/health` 的 `running_jobs` 统计合并活跃 `jobs` 与活跃 `pipeline_runs`。
3. **Run 复用与冲突策略**：Step 3 调用 `/pipeline/start` 时，若存在 `kind='onboarding'` 且状态为 `running` 或 `awaiting_media` 的 Run，直接衔接同一条 Run 并挂载媒体渠道（`draft_focus` 会 `await stage_a_done_event` 确保拿到最新的方法论/世界观）；若已有媒体抓取+编译正在运行且参数相同，幂等返回当前 `run_id`（不重复起双实例）。
4. **个人文档编译范围**：与现有 `handle_daily_digest` 保持一致，`is_self=1` 个人文稿仅用于阶段 A 方法论/世界观归纳，不进入外部材料打分与专题 Wiki 抽取。

#### `wiki_compiler.py` 并行化改造（无破坏兼容）

将 `compile_documents_incrementally` 内部拆出两个可复用的单单元函数：
- `extract_single_document(coord, router, doc_id, *, prompt_ver="v1") -> dict[str, Any]`（命中 `extraction_snapshots` 直接复用，未命中调 LLM 抽取并落快照）。
- `compile_single_topic(coord, router, slug, *, all_snaps=None) -> dict[str, Any]`（增量编译单个专题并保存 Wiki 页面）。
- 原 `compile_documents_incrementally` 改用 `asyncio.Semaphore(4)` 并发调用上述两个函数，保持原有函数签名与返回值完全兼容，现有测试全部通过。

#### 进度计数口径（确保双柱状进度条精准、不倒退）

- **抓取进度条（Crawl Bar）**：
  - `crawl_total` = 所有已列出渠道的 `crawl_item` checkpoint 总数（若某渠道尚在 `crawl_list` 阶段，页面同时展示「发现中…」提示，列出后立即更新总分母）。
  - `crawl_done` = `stage='crawl_item'` 且 `status IN ('done', 'skipped')` 的数量；`crawl_failed` = `status='failed'` 数量。
  - 按 `source_id` 分组返回每个渠道的 `{done, failed, total, status}`。
- **编译进度条（Compile Bar）**：
  - 每个需编译文档计 2 个编译工作单元（`rate` + `extract`），加上待编译的 `compile_topic` 专题单元数（外加 `draft_me_core` / `draft_focus` 单独在顶部阶段条中显示）。
  - `compile_total` / `compile_done` / `compile_failed` 实时从 `pipeline_checkpoints` (`lane='compile'`) 汇总并回写 `pipeline_runs`，同时通过 `/api/v1/jobs/stream` SSE 推送 `pipeline_progress` 事件。

#### 断点自动恢复机制

1. 守护进程启动 `lifespan` 中：
   - 调用 `runner.recover_interrupted_jobs()`，若有 `queued` 任务立即 `asyncio.create_task(runner.run_until_idle())`。
   - 调用 `pipeline.recover_interrupted_runs()`：将所有 `status='running'` 的 `pipeline_runs` 与 `pipeline_checkpoints` 标记为待恢复（checkpoint `running -> pending`），设置 `auto_resumed=true`，并立即创建后台任务 `asyncio.create_task(pipeline.resume_unfinished_runs())`。
2. 恢复逻辑按 checkpoint 幂等跳过：
   - `import_personal`：跳过已 `done` 的文件，只继续导入未完成文件。
   - `draft_me_core`：已 `done` 直接跳过。
   - `crawl_list:<source>`：已 `done` 则不再重复拉列表，直接从 `crawl_item` checkpoint 的 `detail_json.item_ref` 恢复未完成的单条抓取。
   - `crawl_item`：已 `done`（且 `doc_id` 存在）直接跳过抓取，确保其 `rate` / `extract` checkpoint 已入队。
   - `draft_focus` / `rate` / `extract` / `compile_topic` / `digest`：全部按 `status != 'done'` 续跑。
3. 失败隔离：单条抓取或单条 LLM 调用异常仅将该条目 checkpoint 置为 `failed`（记录截断后的安全错误摘要，递增 `retry_count`），不中断整条流水线；其余条目继续跑完后整次 Run 标记为 `completed_with_errors`，用户可在「运行进度」页一键重试失败项或单条重试。

---

### 3.5 新增顶级 Tab「运行进度」（`/progress`）界面设计

顶栏导航升级为 5 个顶级 Tab：
`[今日阅读] [我的 Wiki] [讨论与创作] [导入与引导] [运行进度]`

`ProgressPage.tsx` 布局（遵循 `tokens.css` 暖色纸面编辑部风格，无多余装饰）：

1. **顶部总览栏**：当前 Run 状态徽章（`运行中` / `已自动从断点恢复` / `已完成` / `含失败项`）、操作按钮（`从断点恢复`、`重试全部失败项`、`刷新`）。
2. **五阶段流水线状态条**：横向展示 `① 个人导入` → `② 方法论/世界观` → `③ 媒体抓取` → `④ 当前关注` → `⑤ Wiki 编译`，标注每阶段完成状态与并行/串行标签。
3. **双平放柱状进度条主卡片**（核心视觉焦点）：
   - **抓取进度（Crawl · 串行限速）**：宽幅横向柱状条（绿/强调色 = 已完成，红 = 失败，浅底 = 待抓取），右侧等宽数字展示 `done / total (XX%)`；下方平铺各勾选渠道（RSS / 知乎 / 微博 / X / YouTube / HN）的小型横向进度条与计数。
   - **编译进度（Compile · 4 路并行）**：宽幅横向柱状条，右侧等宽数字展示 `done / total (XX%)`；下方平铺三个子阶段迷你进度条（文档评分 `rate` / 事实抽取 `extract` / 专题 Wiki 编译 `compile_topic`）。
4. **检查点账本（Checkpoints Ledger）**：支持按状态（全部 / 失败 / 进行中 / 已完成）与泳道（导入 / 抓取 / 编译 / 草案）筛选，展示条目名、来源、阶段、状态、重试次数与错误原因，失败行提供「重试此项」按钮。

---

## 4. 新增 / 变更 API 契约清单

| Method & Path | 用途 |
| :--- | :--- |
| `GET /api/v1/onboarding/wizard` | 获取首次引导状态、当前步骤、个人目录、统计、Cookie 与草案状态 |
| `POST /api/v1/onboarding/wizard/state` | 更新 `wizard_step` 或标记 `wizard_completed`（支持跳过/完成） |
| `POST /api/v1/onboarding/personal-dir/preview` | 扫描并预览宿主机个人文档目录的可导入文件清单 |
| `POST /api/v1/onboarding/personal-dir/import` | 宿主机目录路径递归导入 + 触发阶段 A 方法论/世界观归纳 |
| `POST /api/v1/onboarding/personal-dir/upload` | 浏览器文件夹（`webkitdirectory`）递归上传 + 触发阶段 A 方法论/世界观归纳 |
| `GET /api/v1/onboarding/rss-sources` | 获取当前已导入的 RSS 订阅源清单 |
| `GET /api/v1/rss/entries` | 分页/按源/按关键字查询全量 RSS 候选标题流（不入库） |
| `POST /api/v1/rss/entries/{entry_id}/open` | 点击某篇 RSS 标题时按需抓取全文、本地化图片并正式入库 `documents` + 异步编译，直接返回文档详情 |
| `POST /api/v1/credentials/agent-reach/{platform}/login` | 通过 Agent-Reach 打开对应社媒登录页（无桌面时诚实返回提示） |
| `POST /api/v1/credentials/agent-reach/{platform}/sync` | 通过 Agent-Reach CDP 读取该平台 Cookie 并写入 `CookieStore` |
| `GET /api/v1/pipeline/status` | 获取最新/指定 Run 的双泳道进度、渠道拆解与检查点明细 |
| `POST /api/v1/pipeline/start` | 启动抓取+当前关注+并发编译流水线（可选同时标记完成引导） |
| `POST /api/v1/pipeline/resume` | 从最新未完成/含失败项的 Run 断点恢复执行 |
| `POST /api/v1/pipeline/checkpoints/retry` | 重试单个失败 checkpoint 条目 |

---

## 5. 留给实现阶段决定的细节（Builder Discretion）

- 并发信号量具体上限（建议默认 `4`，支持通过构造函数参数注入便于单元测试）。
- `ProgressPage` 检查点列表的默认分页/显示条数（建议默认展示最近 100 条 + 失败项置顶）。
- `personal_docs_dir` 扫描时的单文件大小保护上限（建议 50 MB）与支持扩展名白名单细节。
- `PipelineOrchestrator` 内部轮询/事件防抖间隔（避免每条进度都刷爆 SSE 队列，同时保证实时流畅）。

---

## 6. 验证策略

1. **单元测试与集成测试（离线）**：
   - `--reinit` 保留 `config.yaml`、`cookies/`、`skills/`、`works/`，彻底清空历史抓取、Vault 产物、游标、检查点并重置 `wizard_completed=0`；校验已有守护进程锁时拒绝执行。
   - 个人目录递归扫描与并发导入 + 阶段 A 仅从 `is_self=1` 生成 `methodology.md` / `worldview.md`。
   - 阶段 B 在媒体抓取完成后结合外部媒体信号与个人背景生成 `focus.md`。
   - Agent-Reach 登录与 CDP Cookie 同步（Mock `AgentReachAdapter` / CDP 响应，校验 0 密钥泄漏日志、无图形界面时诚实降级）。
   - 双泳道并发与串行约束测试：证明抓取严格 `concurrency=1`（最大同时运行抓取数 == 1），编译并行 `max_in_flight > 1` 且与抓取重叠执行。
   - 断点恢复测试：在中途模拟中断（注入失败/取消并新建 `PipelineOrchestrator` 实例触发 `recover_interrupted_runs()`），验证已完成条目不重复抓取、不重复调 LLM，仅续跑剩余条目直至完成。
2. **前端测试与构建**：
   - Vitest 覆盖 `deepLink` 新路由 `/progress`、Wizard 步骤状态机、横向进度条百分比计算。
   - `npm --prefix web run test` 与 `npm --prefix web run build`（含 `tsc --noEmit`）全绿。
3. **回归验证**：
   - 全量 `pytest -m "not live" -q` 保持全绿。
