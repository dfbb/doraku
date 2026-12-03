# Doraku `--reinit`, First-Run 3-Step Wizard, Agent-Reach Login & Dual-Lane Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `--reinit` clean reset (preserving config & cookies), a 3-step first-run Wizard + redesigned Onboarding page with recursive personal directory import (both browser folder upload and server-local path) and Agent-Reach social login, two-stage cold-start drafts (Methodology+Worldview after personal import; Current Focus after media crawl), a dual-lane `PipelineOrchestrator` (serial crawl + 4-way parallel import/rate/extract/compile with durable checkpoints and startup auto-resume), and a new top-level `/progress` tab with horizontal bar progress meters.

**Architecture:** Extend SQLite with `app_state`, `pipeline_runs`, and `pipeline_checkpoints` tables, plus a shared process-wide `crawl_lock` on `DorakuContainer` so `PipelineOrchestrator` and legacy `JobRunner` never crawl concurrently. `PipelineOrchestrator` runs Crawl strictly serially (`concurrency=1`) while streaming each ingested document immediately into a 4-way parallel Compute Lane (`Semaphore(4)`) for rating, extraction, and Wiki topic compilation; Stage A (`methodology` + `worldview`) runs right after personal import and Stage B (`focus`) awaits both Crawl and Stage A. The WebGUI adds a 5th top-level tab (`运行进度`) backed by `/api/v1/pipeline/*` and existing `/api/v1/jobs/stream` SSE events.

**Tech Stack:** Python 3.12, FastAPI, SQLite WAL/FTS5, asyncio, httpx, Pydantic v2, React 19, TypeScript 5.7, Vite 6, Vitest, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-03-doraku-wizard-pipeline-design.md`

## Global Constraints

- Linux-only backend daemon & `3rd/runtime/` (macOS accesses WebGUI via Docker/HTTP `127.0.0.1:7788`).
- `3rd/`, `test/`, and `dist/` remain strictly `.gitignore`d; `Agent-Reach` runs strictly from `3rd/refs/Agent-Reach` with isolated `HOME=3rd/runtime/agent-reach-home`.
- `--reinit` MUST strictly preserve `runtime/config.yaml`, `runtime/state/cookies/`, `vault/skills/`, `vault/works/`, `vault/wiki/me/viewpoints/`, and their SQLite records (`plugins_state`, `viewpoints`, `viewpoint_versions`, `works`, `work_citations`, `chat_sessions`, `chat_messages`, `schedules`).
- **RSS 严禁自动入库**：所有 RSS 同步（Wizard 流水线、`daily_rss`、`sync_source("rss")`、`onboarding_cold_start`）只全量抓取启用订阅源 XML 中的全部文章标题与元数据写入 `rss_entries` 表，不抓取正文、不写入 `documents` / `vault/raw/rss/`、不进入自动编译；仅当用户在「今日阅读」点击某篇 RSS 标题调用 `POST /api/v1/rss/entries/{entry_id}/open` 时，才按需抓取正文、本地化图片、排版入库并异步编译该单篇。
- `personal_docs_dir` is strictly a read-only recursive import source directory — NEVER modified and NEVER assigned as `vault_dir` or Wiki storage directory.
- All interviews are Markdown/text (no `.srt`/`.vtt` speaker-splitting); `wiki/me/methodology.md` and `wiki/me/worldview.md` are strictly synthesized from `is_self=1` self-authored blocks and NEVER include interviewer/third-party statements.
- Zero Cookie values or API keys may appear in logs, SQLite checkpoints, or HTTP responses; never bypass CAPTCHA/login gates.
- `src/doraku/widget/` remains 100% Python 3.12 stdlib-only.

## Review Focus

1. **Path traversal in browser folder upload (`webkitdirectory`) & server directory scan**: Relative paths containing `..`, leading `/`, `\x00`, or symlinks escaping the selected directory must be rejected or skipped cleanly without reading/writing outside staging/source bounds.
2. **Double-reinit or reinit while daemon is live**: Running `doraku serve --reinit` or `doraku service start --reinit` while another daemon holds the process lock must fail fast with a clear error before touching any DB or Vault file.
3. **Browser closed before clicking「同步 Cookie」**: When `agent_reach.runtime.cdp.call("Storage.getCookies")` returns `None` after the user closes the Agent-Reach browser window, `/sync` must seamlessly fall back to `0600` `session.json` and filter strictly by platform domains without leaking secrets.
4. **Stage A / Stage B race condition & mid-pipeline restart recovery**: If Crawl finishes faster than Stage A (`draft_me_core`), Stage B (`draft_focus`) must await Stage A before synthesizing `focus.md`; if the daemon crashes mid-run, restart must automatically resume unfinished runs without re-crawling `done` items or re-invoking LLM on already-extracted docs.
5. **Re-clicking Step 3 or existing non-empty DB upgrade**: On an existing non-empty database upgrading to this version without `--reinit`, `wizard_completed` must auto-initialize to `'1'` so existing users are not forced back into the first-run Wizard; clicking `/pipeline/start` twice while running must be idempotent instead of spawning duplicate crawls.
6. **RSS headline-only invariant & click-to-ingest idempotency**: Polling 100+ RSS feeds must index ALL headlines into `rss_entries` with `documents` remaining 0; clicking the same RSS headline twice must fetch and ingest only once, returning the existing `doc_id` on the second click without duplicating files or DB rows.

---

## File Structure

- **Create**:
  - `src/doraku/daemon/reinit.py` — `reinit_workspace(cfg)` safe reset preserving config/cookies/works/viewpoints/skills.
  - `src/doraku/ingest/agent_reach_login.py` — pre-check + non-blocking Agent-Reach browser launcher & CDP/`session.json` cookie sync.
  - `src/doraku/daemon/pipeline.py` — `PipelineOrchestrator` (dual-lane serial Crawl + 4-way parallel Import/Rate/Extract/Compile + checkpoints + startup auto-resume).
  - `src/doraku/api/routers/pipeline.py` — `/api/v1/pipeline/status`, `/start`, `/resume`, `/checkpoints/retry`.
  - `web/src/components/OnboardingWizardFlow.tsx` — shared 3-step Wizard & Onboarding workflow (recursive folder upload + local dir scan, OPML, cookies + Agent-Reach login).
  - `web/src/pages/ProgressPage.tsx` — new top-level `/progress` tab with 5-stage strip, Crawl & Compile horizontal bar meters, and Checkpoint Ledger.
  - Tests: `tests/test_reinit_and_state.py`, `tests/test_two_stage_cold_start_and_parallel_compile.py`, `tests/test_agent_reach_login_sync.py`, `tests/test_pipeline_orchestrator.py`, `tests/test_wizard_and_pipeline_api.py`, `web/src/__tests__/wizard-progress.test.ts`.
- **Modify**:
  - `src/doraku/storage/db.py` — `app_state`, `pipeline_runs`, `pipeline_checkpoints` tables + `get_app_state` / `set_app_state` / `is_wizard_completed` helpers.
  - `src/doraku/config.py` — add `personal_docs_dir: str = ""` to `DorakuConfig`.
  - `src/doraku/daemon/cli.py`, `src/doraku/daemon/service.py` — add `--reinit` to `serve` and `service start`.
  - `src/doraku/llm/cold_start.py` — split into `synthesize_personal_core_drafts` + `synthesize_current_focus_draft` (keep `run_cold_start_synthesis` facade).
  - `src/doraku/llm/wiki_compiler.py` — extract `extract_single_document` + `compile_single_topic`; parallelize `compile_documents_incrementally`.
  - `src/doraku/ingest/cookies.py` — add `import_cdp_cookies(platform, cookies)`.
  - `src/doraku/ingest/personal.py` — add `scan_personal_directory(root_dir)` read-only recursive scanner.
  - `src/doraku/api/deps.py`, `src/doraku/api/app.py`, `src/doraku/api/routers/system.py`, `src/doraku/api/routers/onboarding.py`, `src/doraku/api/routers/sources_m2.py` — wire `crawl_lock`, `PipelineOrchestrator`, auto-resume in `lifespan`, Wizard/personal-dir/Agent-Reach endpoints, and `/health.running_jobs`.
  - `web/src/api/deepLink.ts`, `web/src/App.tsx`, `web/src/pages/OnboardingPage.tsx`, `web/src/styles/tokens.css` — first-run Wizard routing, redesigned Onboarding, 5th top-level `/progress` tab, horizontal bar CSS.

---

### Task 1: Schema (`app_state` / `pipeline_*`), Config `personal_docs_dir`, and `--reinit` Launcher Reset

**Files:**
- Modify: `src/doraku/storage/db.py`
- Modify: `src/doraku/config.py`
- Create: `src/doraku/daemon/reinit.py`
- Modify: `src/doraku/daemon/cli.py`
- Modify: `src/doraku/daemon/service.py`
- Test: `tests/test_reinit_and_state.py`

**Interfaces:**
- Consumes: `DorakuConfig`, `Database`, `StorageCoordinator.acquire_process_lock` / `release_process_lock` / `ensure_vault_layout` / `rebuild_index_md`, `CookieStore`
- Produces:
  - `Database.get_app_state(key: str, default: str = "") -> str`
  - `Database.set_app_state(key: str, value: str) -> None`
  - `Database.is_wizard_completed(vault_dir: Path | None = None) -> bool`
  - `DorakuConfig.personal_docs_dir: str`
  - `reinit_workspace(cfg: DorakuConfig, *, acquire_lock: bool = True) -> dict[str, Any]`
  - CLI flags: `doraku serve --reinit`, `doraku service start --reinit`

- [ ] **Step 1: Write failing tests in `tests/test_reinit_and_state.py`**

```python
def test_app_state_and_existing_db_wizard_upgrade(tmp_path: Path):
    # Fresh DB -> is_wizard_completed() is False
    # Existing non-empty DB (with 1 document and no app_state row) -> auto-initializes wizard_completed='1'

def test_reinit_preserves_config_cookies_works_viewpoints_skills_and_clears_crawl(tmp_path: Path):
    # Populate config.yaml (owner_names, personal_docs_dir), cookies (zhihu), vault/skills/custom/SKILL.md,
    # vault/works/w1/deck.md, vault/wiki/me/viewpoints/vp1.md (+ DB rows in viewpoints, works, chat_sessions, plugins_state),
    # AND crawled docs in raw/web, raw/assets, wiki/topics, wiki/me/methodology.md, source_cursors, jobs, pipeline_runs, rss sources.
    # Run reinit_workspace(cfg).
    # Assert preserved: config.yaml, cookies, skills/custom/SKILL.md (+ wiki_pages/search_fts entry), works, viewpoints, chat_sessions, plugins_state.
    # Assert cleared: raw/web, raw/assets, wiki/topics, wiki/me/methodology.md, documents==0, source_cursors==0, jobs==0, pipeline_runs==0, rss sources==0, schedules.last_run_at IS NULL.
    # Assert app_state['wizard_completed'] == '0' and app_state['wizard_step'] == '1'.

def test_reinit_refuses_when_daemon_lock_held(tmp_path: Path):
    # Acquire StorageCoordinator.acquire_process_lock() in-process, then call reinit_workspace(cfg, acquire_lock=True).
    # Expect RuntimeError mentioning lock/running daemon, and verify existing documents are untouched.

def test_cli_parses_reinit_flag_on_serve_and_service_start(monkeypatch, tmp_path: Path):
    # Verify `doraku serve --reinit` invokes reinit_workspace before uvicorn.run, and `doraku service start --reinit` invokes reinit_workspace before start_service.
```

- [ ] **Step 2: Run test to verify it fails**

Run: `3rd/runtime/venv/bin/pytest tests/test_reinit_and_state.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'doraku.daemon.reinit'`)

- [ ] **Step 3: Implement schema tables/helpers, `personal_docs_dir`, `reinit_workspace`, and CLI flags**

  - In `src/doraku/storage/db.py`: append `rss_entries`, `app_state`, `pipeline_runs`, `pipeline_checkpoints` + indexes to `SCHEMA_SQL`; add `get_app_state`, `set_app_state`, and `is_wizard_completed(vault_dir)` (if `wizard_completed` key absent, returns `True` and persists `'1'` when `documents` count > 0 or `(vault_dir / "wiki/me/methodology.md").exists()`, else returns `False`).
  - In `src/doraku/config.py`: add `personal_docs_dir: str = ""` to `DorakuConfig`.
  - Create `src/doraku/daemon/reinit.py` with `reinit_workspace(cfg: DorakuConfig, *, acquire_lock: bool = True) -> dict[str, Any]` implementing the exact Table 3.1 preservation/clear contract (including clearing `rss_entries`, preserving `skills/%` and `wiki/me/viewpoints/%` in `wiki_pages` / `file_sync_stamps`, re-indexing preserved `skills/` and `viewpoints/` into `search_fts`, clearing `raw/*` subdirectories while recreating empty dirs, resetting `schedules.last_run_at`/`next_run_at`, setting `wizard_completed='0'` and `wizard_step='1'`).
  - In `src/doraku/daemon/cli.py`: add `--reinit` to `serve` and `service` parsers (only allowed with `action == "start"` on `service`); call `reinit_workspace(cfg)` before launching `uvicorn.run` or `start_service` (never writing `--reinit` into systemd `ExecStart`).

- [ ] **Step 4: Run tests to verify pass**

Run: `3rd/runtime/venv/bin/pytest tests/test_reinit_and_state.py -v`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add src/doraku/storage/db.py src/doraku/config.py src/doraku/daemon/reinit.py src/doraku/daemon/cli.py src/doraku/daemon/service.py tests/test_reinit_and_state.py
git commit -m "feat(cli): add --reinit workspace reset and pipeline/app_state schema"
```

---

### Task 2: Two-Stage Personal Draft Synthesis & Parallel Wiki Compiler Units

**Files:**
- Modify: `src/doraku/llm/cold_start.py`
- Modify: `src/doraku/llm/wiki_compiler.py`
- Test: `tests/test_two_stage_cold_start_and_parallel_compile.py`

**Interfaces:**
- Consumes: `StorageCoordinator`, `LLMRouter` (`complete_json`), `extraction_snapshots` table
- Produces:
  - `synthesize_personal_core_drafts(coord: StorageCoordinator, router: LLMRouter) -> dict[str, Path]` (returns `{"methodology": Path, "worldview": Path}`)
  - `synthesize_current_focus_draft(coord: StorageCoordinator, router: LLMRouter) -> Path` (returns `wiki/me/focus.md` `Path`)
  - `run_cold_start_synthesis(coord: StorageCoordinator, router: LLMRouter) -> dict[str, Path]` (backward-compatible facade calling Stage A then Stage B)
  - `extract_single_document(coord: StorageCoordinator, router: Any, doc_id: str, *, prompt_ver: str = "v1") -> dict[str, Any]`
  - `compile_single_topic(coord: StorageCoordinator, router: Any, slug: str, *, all_snaps: list[tuple[int, dict[str, Any]]] | None = None) -> dict[str, Any]`
  - `compile_documents_incrementally(coord: StorageCoordinator, router: Any, doc_ids: list[str], *, prompt_ver: str = "v1", max_concurrency: int = 4) -> dict[str, Any]`

- [ ] **Step 1: Write failing tests in `tests/test_two_stage_cold_start_and_parallel_compile.py`**

```python
async def test_stage_a_synthesizes_only_methodology_and_worldview_from_self_blocks(tmp_path: Path):
    # Ingest 1 personal interview (interviewer + self) and 1 external bookmark.
    # Call synthesize_personal_core_drafts(coord, capturing_router).
    # Assert methodology.md & worldview.md created with self citations; focus.md NOT created yet; interviewer & external text absent from prompts.

async def test_stage_b_synthesizes_focus_from_crawled_media_and_personal_context(tmp_path: Path):
    # Seed methodology.md, worldview.md, enabled RSS sources, and 3 external crawled docs (zhihu/weibo/x).
    # Call synthesize_current_focus_draft(coord, capturing_router).
    # Assert prompt contains crawled media titles/channels AND personal context; focus.md created with 4 buckets and status='active_draft'.

async def test_stage_a_and_b_graceful_starter_when_empty(tmp_path: Path):
    # Call both on empty DB with ExplodingRouter -> neither calls LLM and neither raises ValueError.

async def test_parallel_wiki_compiler_runs_extraction_and_topics_concurrently(tmp_path: Path):
    # Ingest 4 external docs producing 3 distinct topic slugs; fake router sleeps 0.05s and tracks max_in_flight.
    # Call compile_documents_incrementally(coord, slow_router, doc_ids, max_concurrency=4).
    # Assert extract max_in_flight >= 2, topic compile max_in_flight >= 2, all 3 topic .md files written, and second call reuses snapshots (0 LLM calls).
```

- [ ] **Step 2: Run test to verify it fails**

Run: `3rd/runtime/venv/bin/pytest tests/test_two_stage_cold_start_and_parallel_compile.py -v`
Expected: FAIL (`ImportError: cannot import name 'synthesize_personal_core_drafts'`)

- [ ] **Step 3: Implement Stage A/B synthesis and parallel compiler units**

  - In `src/doraku/llm/cold_start.py`:
    - Add Pydantic models `PersonalCoreOutput(methodology_md, worldview_md)` and `CurrentFocusOutput(focus_long_term, focus_current, focus_occasional, focus_paused)`.
    - Implement `synthesize_personal_core_drafts` (Stage A: strict `is_self=1` self blocks, 4-way parallel Map + Reduce -> `wiki/me/methodology.md` + `wiki/me/worldview.md`, starter draft fallback when empty).
    - Implement `synthesize_current_focus_draft` (Stage B: builds budgeted <=12,000-char context from recent `is_self=0` crawled docs + enabled RSS sources + condensed `methodology.md`/`worldview.md` excerpts -> LLM `CurrentFocusOutput` -> `wiki/me/focus.md`, starter fallback when both personal & media empty).
    - Keep `run_cold_start_synthesis` delegating to Stage A + Stage B so all existing callers/tests pass unchanged.
  - In `src/doraku/llm/wiki_compiler.py`:
    - Extract `extract_single_document` (snapshot cache hit check + LLM extract + SQLite upsert, returning `{doc_id, reused, topics, affected_topics}`) and `compile_single_topic` (compiles one topic slug, updates `wiki/topics/{slug}.md` and `compiled_topics` in `extraction_snapshots`).
    - Update `compile_documents_incrementally` to run `extract_single_document` concurrently (`Semaphore(max_concurrency)`) and then `compile_single_topic` concurrently (`Semaphore(max_concurrency)`), finishing with a single `coord.rebuild_index_md()`.

- [ ] **Step 4: Run tests and existing cold-start/compiler tests**

Run: `3rd/runtime/venv/bin/pytest tests/test_two_stage_cold_start_and_parallel_compile.py tests/test_llm_cold_start_and_rating.py tests/test_wiki_compiler_and_proposals.py -v`
Expected: All passed

- [ ] **Step 5: Commit**

```bash
git add src/doraku/llm/cold_start.py src/doraku/llm/wiki_compiler.py tests/test_two_stage_cold_start_and_parallel_compile.py
git commit -m "feat(llm): split two-stage cold-start drafts and parallelize wiki compiler"
```

---

### Task 3: Agent-Reach Dedicated Browser Login & CDP / `session.json` Cookie Sync

**Files:**
- Modify: `src/doraku/ingest/cookies.py`
- Create: `src/doraku/ingest/agent_reach_login.py`
- Modify: `src/doraku/api/routers/sources_m2.py`
- Test: `tests/test_agent_reach_login_sync.py`

**Interfaces:**
- Consumes: `CookieStore`, `PLATFORM_DOMAINS`, `DorakuConfig.resolved_agent_reach_home()`, `PluginRegistry.diagnose`, `StructuredLogger`
- Produces:
  - `CookieStore.import_cdp_cookies(platform: str, cdp_cookies: list[dict[str, Any]]) -> int`
  - `AgentReachLoginService(agent_reach_home: Path, cookie_store: CookieStore, logger: StructuredLogger, ...)` with:
    - `LOGIN_URLS: dict[str, str]` (`zhihu`, `weibo`, `x`, `youtube`, `hackernews`)
    - `check_browser_ready() -> dict[str, Any]` (`{available, display_available, chrome_found, status, hint}`)
    - `async start_login(platform: str) -> dict[str, Any]` (pre-check + non-blocking background browser launch, never triggers 200MB download in HTTP request)
    - `async sync_cookies(platform: str) -> dict[str, Any]` (tries live CDP `Storage.getCookies`, falls back to `0600` `session.json` when browser closed, imports into `CookieStore`)
  - API routes:
    - `POST /api/v1/credentials/agent-reach/{platform}/login`
    - `POST /api/v1/credentials/agent-reach/{platform}/sync`

- [ ] **Step 1: Write failing tests in `tests/test_agent_reach_login_sync.py`**

```python
async def test_login_precheck_reports_display_unavailable_and_setup_required_without_blocking(tmp_path: Path):
    # Mock missing DISPLAY -> status == "display_unavailable", ok is False, launcher not invoked.
    # Mock DISPLAY present + missing chrome_binary -> status == "setup_required", ok is False.
    # Mock DISPLAY + chrome present -> status == "launching", ok is True, opened_url == "https://x.com/i/flow/login".

async def test_sync_cookies_uses_cdp_then_falls_back_to_session_json_without_secret_leak(tmp_path: Path):
    # Case 1: live CDP returns cookies for zhihu (z_c0=SECRET_ZHIHU_1) + unrelated domain cookie -> only zhihu imported, CookieStore.platform_status('zhihu')['has_auth'] is True.
    # Case 2: browser closed (CDP returns None), session.json contains weibo SUB=SECRET_WEIBO_2 (non-expired) -> fallback imports weibo cookie, has_auth is True.
    # Verify neither SECRET_ZHIHU_1 nor SECRET_WEIBO_2 appears anywhere in JSONL logs or returned dict.

def test_agent_reach_login_and_sync_api_endpoints(tmp_path: Path):
    # TestClient calls POST /api/v1/credentials/agent-reach/zhihu/login and /sync (with mocked runner), asserts 200 and updated plugin status, plus 400 on unknown platform.
```

- [ ] **Step 2: Run test to verify it fails**

Run: `3rd/runtime/venv/bin/pytest tests/test_agent_reach_login_sync.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'doraku.ingest.agent_reach_login'`)

- [ ] **Step 3: Implement `import_cdp_cookies`, `AgentReachLoginService`, and API routes**

  - In `src/doraku/ingest/cookies.py`: add `import_cdp_cookies(self, platform: str, cdp_cookies: list[dict[str, Any]]) -> int` filtering by `PLATFORM_DOMAINS[platform]`, skipping expired cookies, converting to Netscape lines, writing atomically with `0600` permissions via existing store mechanics.
  - Create `src/doraku/ingest/agent_reach_login.py`:
    - `LOGIN_URLS` for all 5 platforms (`x`, `zhihu`, `weibo`, `youtube`, `hackernews`).
    - Subprocess helper invokes `sys.executable` with `HOME=str(agent_reach_home)` and `PYTHONPATH=str(agent_reach_repo)` to run minimal one-liners against `agent_reach.runtime.browser` (`chrome_binary()`, `start(url)`) and `agent_reach.runtime.cdp` (`call("Storage.getCookies")`), with injectable callables for clean offline unit testing.
    - `start_login(platform)` runs pre-checks synchronously (fast <100ms), then spawns a detached/background `asyncio.create_task` calling `browser.start(login_url)` and immediately returns `{ok: True, status: "launching", platform, opened_url}`.
    - `sync_cookies(platform)` calls CDP first; if CDP returns empty/None, reads `agent_reach_home / ".agent-reach" / "browser" / "session.json"` safely (bounded <= 4 MB, no symlink outside home), imports matching cookies into `CookieStore`, logs only non-secret counts.
  - In `src/doraku/api/routers/sources_m2.py`: add `POST /credentials/agent-reach/{platform}/login` and `POST /credentials/agent-reach/{platform}/sync` (calling `registry.diagnose(platform)` after sync).

- [ ] **Step 4: Run tests**

Run: `3rd/runtime/venv/bin/pytest tests/test_agent_reach_login_sync.py tests/test_m2_cookies_and_registry.py -v`
Expected: All passed

- [ ] **Step 5: Commit**

```bash
git add src/doraku/ingest/cookies.py src/doraku/ingest/agent_reach_login.py src/doraku/api/routers/sources_m2.py tests/test_agent_reach_login_sync.py
git commit -m "feat(auth): add Agent-Reach browser login and CDP/session.json cookie sync"
```

---

### Task 4: Dual-Lane `PipelineOrchestrator`, Recursive Personal Dir Scanner & Auto-Resume

**Files:**
- Modify: `src/doraku/ingest/personal.py`
- Modify: `src/doraku/ingest/plugins/rss.py`
- Create: `src/doraku/daemon/pipeline.py`
- Modify: `src/doraku/api/deps.py`
- Modify: `src/doraku/api/app.py`
- Test: `tests/test_pipeline_orchestrator.py`

**Interfaces:**
- Consumes: `Database`, `StorageCoordinator`, `StructuredLogger`, `JobEventBus`, `PluginRegistry`, `RssSourcePlugin`, `BookmarkSourcePlugin` list, `LLMRouter`, `synthesize_personal_core_drafts`, `synthesize_current_focus_draft`, `rate_document`, `extract_single_document`, `compile_single_topic`, `build_daily_recommendations`, `generate_proposals_for_documents`, `localize_markdown_images`
- Produces:
  - `scan_personal_directory(root_dir: Path, *, max_file_bytes: int = 50 * 1024 * 1024) -> list[dict[str, Any]]` (read-only recursive scan of `.md`/`.markdown`/`.txt`/`.pdf`/`.epub`, rejecting symlinks escaping `root_dir`, skipping hidden dirs / `node_modules` / `__pycache__`)
  - `RssSourcePlugin.list_new_items(cursor, *, source_ids=None, all_entries=False)` (`all_entries=True` skips `max_per_feed` and `lookback_days` to capture ALL feed headlines)
  - `upsert_rss_entries(db: Database, items: list[ItemRef]) -> dict[str, int]` (writes headlines into `rss_entries` ONLY — zero `documents` writes!)
  - `PipelineOrchestrator`:
    - `start_personal_import(source_dir: Path, *, owner_names: list[str], run_id: str | None = None) -> str`
    - `start_media_pipeline(*, sources: list[str], bookmark_max_per_source: int = 50, run_id: str | None = None) -> str`
    - `get_status(run_id: str | None = None) -> dict[str, Any]`
    - `recover_interrupted_runs() -> int`
    - `async resume_unfinished_runs() -> list[str]`
    - `async retry_checkpoint(run_id: str, stage: str, item_key: str) -> dict[str, Any]`
  - `DorakuContainer.crawl_lock: asyncio.Lock` and `DorakuContainer.pipeline: PipelineOrchestrator`

- [ ] **Step 1: Write failing tests in `tests/test_pipeline_orchestrator.py`**

```python
def test_scan_personal_directory_recursive_and_blocks_symlink_escape(tmp_path: Path):
    # Creates caifang/iv.md, speech/talk.md, think/note.md, .git/ignored.md, escape_link -> outside.md.
    # Verifies only valid in-root supported files returned with accurate source_type categories and source files untouched.

async def test_pipeline_serial_crawl_parallel_compile_and_two_stage_drafts(tmp_path: Path):
    # Stub 2 sources (zhihu + weibo, 3 items each) recording crawl_in_flight; slow fake LLM recording compile_in_flight & stage_a vs stage_b ordering.
    # Step 1: start_personal_import(personal_dir) -> wait -> asserts methodology.md & worldview.md created, run status == 'awaiting_media'.
    # Step 3: start_media_pipeline(sources=['zhihu', 'weibo']) -> attaches to SAME run_id!
    # Assert crawl max_in_flight == 1, compile max_in_flight >= 2, compile started BEFORE crawl finished (overlap!),
    # stage B (focus.md) ran AFTER crawl finished AND after stage A, source_cursors committed after all items done,
    # get_status() returns crawl.done==6/total==6, compile.done==compile.total, is_self=1 docs excluded from external rate/extract.

async def test_pipeline_stage_b_waits_for_slow_stage_a_barrier(tmp_path: Path):
    # Stage A sleeps 0.15s while fast Crawl finishes in 0.02s -> assert Stage B starts strictly AFTER Stage A completes.

async def test_pipeline_auto_resume_after_crash_skips_completed_checkpoints(tmp_path: Path):
    # Simulate mid-run crash: item 1 crawled+rated+extracted (done), item 2 crawl_item=pending, item 3 failed.
    # Construct fresh PipelineOrchestrator on same DB, call recover_interrupted_runs() + resume_unfinished_runs().
    # Assert item 1 was NEVER re-fetched or re-extracted, items 2 & 3 finish, run reaches 'completed', auto_resumed=True in status.

async def test_rss_crawl_indexes_all_headlines_without_ingesting_into_documents(tmp_path: Path):
    # Seed 2 RSS feeds with 25 entries total (including entries > 7 days old and > 10 per feed).
    # Run PipelineOrchestrator with sources=['rss'] AND test handle_daily_rss.
    # Assert rss_entries count == 25, documents count == 0, vault/raw/rss has 0 files, fetch_item_content never called.

async def test_crawl_lock_prevents_concurrent_job_runner_and_pipeline_crawl(tmp_path: Path):
    # Run JobRunner sync_source concurrently with PipelineOrchestrator crawl -> shared crawl_lock ensures max_concurrent_crawls == 1.
```

- [ ] **Step 2: Run test to verify it fails**

Run: `3rd/runtime/venv/bin/pytest tests/test_pipeline_orchestrator.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'doraku.daemon.pipeline'`)

- [ ] **Step 3: Implement `scan_personal_directory`, `PipelineOrchestrator`, and wire `crawl_lock` + startup auto-resume**

  - In `src/doraku/ingest/personal.py`: add `scan_personal_directory(root_dir: Path, *, max_file_bytes: int = 50 * 1024 * 1024) -> list[dict[str, Any]]` (pure read-only scan, `.md`/`.markdown`/`.txt`/`.pdf`/`.epub`, resolves symlinks with `is_relative_to(root_resolved)` check, returns `{abs_path, rel_path, source_type, size_bytes}`).
  - Create `src/doraku/daemon/pipeline.py` implementing `PipelineOrchestrator`:
    - Checkpoints persisted atomically in `pipeline_checkpoints` (`import_personal`, `draft_me_core`, `crawl_list`, `crawl_item`, `draft_focus`, `rate`, `extract`, `compile_topic`, `digest`).
    - Serial Crawl Lane acquires `self.crawl_lock`:
      - For `rss`: polls each enabled feed XML sequentially (`all_entries=True`, zero truncation & zero lookback cutoff) and upserts all headlines into `rss_entries` via `upsert_rss_entries` (checkpoint `crawl_item` per RSS feed `rss_feed:<src_id>`; NEVER fetches article bodies, NEVER writes `documents`, NEVER enqueues into `compile_queue`!).
      - For social platforms (`zhihu`, `weibo`, `x`, `youtube`, `hackernews`): lists each selected source once (saving `item_ref` + pending `next_cursor` in checkpoint; caps at `bookmark_max_per_source`, default 50), fetches items sequentially with image localization (`localize_markdown_images`), commits `source_cursors` only when all source items are `done` and not truncated, and feeds each `doc_id` immediately into `compile_queue`.
    - Also update `handle_daily_rss`, `handle_onboarding_cold_start`, and `handle_sync_source("rss")` in `src/doraku/api/app.py` to index all RSS headlines into `rss_entries` ONLY (never auto-ingesting RSS bodies into `documents`).
    - Parallel Compute Lane uses `asyncio.Semaphore(self.max_concurrency)` (default 4) for personal dir import (`asyncio.to_thread`), `rate_document` + `extract_single_document` consuming `compile_queue` concurrently with Crawl, then parallel `compile_single_topic`, then `rebuild_index_md` + `build_daily_recommendations` + `generate_proposals_for_documents`.
    - `draft_focus` awaits `stage_a_done_event` + `crawl_done_event` before calling `synthesize_current_focus_draft`.
    - `recover_interrupted_runs()` resets `running` checkpoints -> `pending` and sets `auto_resumed=True`; `resume_unfinished_runs()` re-runs only non-`done` checkpoints.
    - Publishes `pipeline_progress` / `pipeline_stage` / `pipeline_checkpoint` on `JobEventBus`.
  - In `src/doraku/api/deps.py` & `src/doraku/api/app.py`: attach `crawl_lock = asyncio.Lock()` and `pipeline = PipelineOrchestrator(...)` to `DorakuContainer`; wrap `handle_onboarding_cold_start`, `handle_daily_rss`, `handle_daily_bookmarks`, and `handle_sync_source` crawl sections with `async with container.crawl_lock:`; in `lifespan` call `runner.recover_interrupted_jobs()` + `pipeline.recover_interrupted_runs()` and immediately launch background tasks for `runner.run_until_idle()` and `pipeline.resume_unfinished_runs()`.

- [ ] **Step 4: Run tests**

Run: `3rd/runtime/venv/bin/pytest tests/test_pipeline_orchestrator.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add src/doraku/ingest/personal.py src/doraku/daemon/pipeline.py src/doraku/api/deps.py src/doraku/api/app.py tests/test_pipeline_orchestrator.py
git commit -m "feat(daemon): add dual-lane PipelineOrchestrator with checkpoints and auto-resume"
```

---

### Task 5: Wizard, Personal Dir Upload/Import & Pipeline REST/SSE APIs

**Files:**
- Modify: `src/doraku/api/routers/onboarding.py`
- Modify: `src/doraku/api/routers/feed.py`
- Create: `src/doraku/api/routers/pipeline.py`
- Modify: `src/doraku/api/routers/system.py`
- Modify: `src/doraku/api/app.py`
- Test: `tests/test_wizard_and_pipeline_api.py`

**Interfaces:**
- Consumes: `DorakuContainer.pipeline`, `scan_personal_directory`, `Database.is_wizard_completed` / `set_app_state`, `AgentReachLoginService.check_browser_ready`, `RssSourcePlugin.fetch_item_content`, `localize_markdown_images`
- Produces HTTP endpoints:
  - `GET /api/v1/onboarding/wizard`
  - `POST /api/v1/onboarding/wizard/state` (`{wizard_step?: int, wizard_completed?: bool}`)
  - `POST /api/v1/onboarding/personal-dir/preview` (`{path: str}`)
  - `POST /api/v1/onboarding/personal-dir/import` (`{path: str, owner_names?: list[str]}`)
  - `POST /api/v1/onboarding/personal-dir/upload` (multipart `files: list[UploadFile]`, `relative_paths: list[str]`, `owner_names: str`)
  - `GET /api/v1/onboarding/rss-sources`
  - `GET /api/v1/rss/entries` (`?source_id=&q=&status=&limit=100&offset=0`)
  - `POST /api/v1/rss/entries/{entry_id}/open` (on-demand fetch + localize images + ingest into `documents` + trigger async single-doc rate/compile + return document detail; idempotent on second click!)
  - `GET /api/v1/pipeline/status` (`?run_id=...`)
  - `POST /api/v1/pipeline/start` (`{sources?: list[str], mark_wizard_completed?: bool, bookmark_max_per_source?: int}`)
  - `POST /api/v1/pipeline/resume` (`{run_id?: str, retry_failed?: bool}`)
  - `POST /api/v1/pipeline/checkpoints/retry` (`{run_id: str, stage: str, item_key: str}`)

- [ ] **Step 1: Write failing tests in `tests/test_wizard_and_pipeline_api.py`**

```python
def test_wizard_state_and_personal_dir_preview_and_import_api(tmp_path: Path):
    # Fresh app -> GET /api/v1/onboarding/wizard returns wizard_completed=False, first_run=True.
    # POST /onboarding/personal-dir/preview with temp personal dir -> returns file count & categories; non-existent path returns 400.
    # POST /onboarding/personal-dir/import -> saves personal_docs_dir & owner_names (WITHOUT changing cfg.vault_dir!), returns run_id;
    # after completion, GET /api/v1/pipeline/status reports import & draft_me_core done, methodology & worldview exist.

def test_personal_dir_browser_upload_preserves_subdirs_and_blocks_traversal(tmp_path: Path):
    # POST /onboarding/personal-dir/upload with relative_paths=['caifang/202601-访谈.md', '../evil.md'] ->
    # traversal rejected with 400; valid multipart upload stages safely under runtime/staging and classifies caifang/ as personal_interview.

def test_rss_entry_click_fetches_and_ingests_on_demand_idempotently(tmp_path: Path):
    # Seed 1 row in rss_entries (ingested_doc_id=None); assert documents count == 0.
    # First POST /api/v1/rss/entries/{id}/open -> fetches article HTML, formats Markdown, ingests into documents (source_type='rss'), sets rss_entries.status='ingested', returns full document detail with blocks.
    # Second POST /api/v1/rss/entries/{id}/open -> does NOT refetch upstream, returns same doc_id & detail (documents count stays 1).

def test_pipeline_start_resume_retry_and_health_running_jobs(tmp_path: Path):
    # POST /api/v1/pipeline/start with mark_wizard_completed=True -> flips wizard_completed=True, returns run_id.
    # Calling /pipeline/start again while active returns idempotent run_id.
    # GET /api/v1/pipeline/status returns crawl & compile bar metrics, by_source, stages, checkpoints.
    # POST /api/v1/pipeline/checkpoints/retry on a failed checkpoint retries only that item.
```

- [ ] **Step 2: Run test to verify it fails**

Run: `3rd/runtime/venv/bin/pytest tests/test_wizard_and_pipeline_api.py -v`
Expected: FAIL (`404 Not Found` on `/api/v1/onboarding/wizard`)

- [ ] **Step 3: Implement onboarding Wizard/dir endpoints, `pipeline.py` router, and `/health` running count**

  - In `src/doraku/api/routers/feed.py`: add `GET /api/v1/rss/entries` (filterable by `source_id`, `q`, `status`, returning `{total, items}`) and `POST /api/v1/rss/entries/{entry_id}/open` (idempotently fetches full body via `c.rss_plugin.fetch_item_content`, localizes images & formats Markdown, ingests into `documents` with `source_type="rss"`, updates `rss_entries.ingested_doc_id`/`status='ingested'`, fires non-blocking background rating + incremental extraction, and returns full document detail payload matching `/api/v1/documents/{doc_id}`).
  - In `src/doraku/api/routers/onboarding.py`: implement `/wizard`, `/wizard/state`, `/personal-dir/preview`, `/personal-dir/import` (verifying `cfg.vault_dir` is NEVER mutated), `/personal-dir/upload` (strictly validating every relative path has no `..`, leading `/`, or `\x00`, staging into `cfg.runtime_dir / "staging" / f"personal_upload_{new_id()}"`, invoking `pipeline.start_personal_import`), and `/rss-sources`.
  - Create `src/doraku/api/routers/pipeline.py` exposing `/pipeline/status`, `/pipeline/start`, `/pipeline/resume`, `/pipeline/checkpoints/retry`, and mount in `src/doraku/api/app.py`.
  - In `src/doraku/api/routers/system.py`: include `COUNT(*) FROM pipeline_runs WHERE status = 'running'` in `/api/v1/health`'s `running_jobs` and expose `wizard_completed` boolean.

- [ ] **Step 4: Run tests**

Run: `3rd/runtime/venv/bin/pytest tests/test_wizard_and_pipeline_api.py tests/test_api_and_scheduler.py -v`
Expected: All passed

- [ ] **Step 5: Commit**

```bash
git add src/doraku/api/routers/onboarding.py src/doraku/api/routers/pipeline.py src/doraku/api/routers/system.py src/doraku/api/app.py tests/test_wizard_and_pipeline_api.py
git commit -m "feat(api): add wizard, recursive personal dir import/upload, and pipeline status endpoints"
```

---

### Task 6: WebGUI First-Run 3-Step Wizard & Redesigned Onboarding Page

**Files:**
- Modify: `web/src/api/deepLink.ts`
- Create: `web/src/components/OnboardingWizardFlow.tsx`
- Modify: `web/src/pages/OnboardingPage.tsx`
- Modify: `web/src/App.tsx`
- Modify: `web/src/styles/tokens.css`
- Test: `web/src/__tests__/wizard-progress.test.ts`

**Interfaces:**
- Consumes: `/api/v1/onboarding/wizard`, `/wizard/state`, `/personal-dir/preview`, `/personal-dir/import`, `/personal-dir/upload`, `/opml`, `/rss-sources`, `/credentials/cookies/upload`, `/credentials/agent-reach/{platform}/login`, `/credentials/agent-reach/{platform}/sync`, `/plugins/*`, `/pipeline/start`
- Produces:
  - `RouteKey = "reading" | "wiki" | "studio" | "onboarding" | "progress"` in `deepLink.ts`
  - `shouldAutoEnterWizard(wizardCompleted: boolean, initialLink: DeepLinkTarget, pathname: string) -> boolean`
  - `OnboardingWizardFlow` component supporting `mode: "wizard" | "manage"`, `onCompleteToProgress: () => void`, `onSkipWizard?: () => void`

- [ ] **Step 1: Write failing frontend tests in `web/src/__tests__/wizard-progress.test.ts`**

```ts
describe("Wizard routing and progress helpers", () => {
  it("parses /progress deep link as progress route", () => {
    expect(parseDeepLink("/progress", "").route).toBe("progress");
  });

  it("auto-enters wizard only on first run without explicit deep link", () => {
    expect(shouldAutoEnterWizard(false, parseDeepLink("/", ""), "/")).toBe(true);
    expect(shouldAutoEnterWizard(true, parseDeepLink("/", ""), "/")).toBe(false);
    expect(shouldAutoEnterWizard(false, parseDeepLink("/reading", "?doc=doc_1"), "/reading")).toBe(false);
    expect(shouldAutoEnterWizard(false, parseDeepLink("/progress", ""), "/progress")).toBe(false);
  });
});
```

- [ ] **Step 2: Run Vitest to verify it fails**

Run: `PATH="$PWD/3rd/runtime/node/bin:$PATH" npm --prefix web run test`
Expected: FAIL (`shouldAutoEnterWizard` / `/progress` route not defined)

- [ ] **Step 3: Implement `deepLink.ts` updates, `OnboardingWizardFlow.tsx`, redesigned `OnboardingPage.tsx`, and Wizard auto-entry in `App.tsx`**

  - In `web/src/api/deepLink.ts`: extend `RouteKey` with `"progress"`, map `/progress` in `routeFromPathname`, export `shouldAutoEnterWizard`.
  - Create `web/src/components/OnboardingWizardFlow.tsx` following Doraku's warm editorial style (`tokens.css`):
    - Clean 3-step horizontal indicator (`1. 个人文档目录` → `2. RSS OPML` → `3. Cookie 与社媒登录`).
    - Step 1: Clear notice that the directory is strictly for recursive import/upload (NOT the Wiki/Vault dir); `owner_names` input; **both** browser folder picker (`webkitdirectory`, sending `files` + `relative_paths` to `/personal-dir/upload`) AND server-local path input (`扫描预览` + `导入并归纳方法论与世界观` -> `/personal-dir/import`); live status chip showing Stage A (`methodology` + `worldview`) progress; collapsible secondary manual single-file / Skill upload.
    - Step 2: OPML upload + imported RSS feeds count/preview list + collapsible single-URL import.
    - Step 3: `cookies.txt` upload + social media cards (`zhihu`, `weibo`, `x`, `youtube`, `hackernews`, plus `rss` & `active_search` toggles) with sync checkbox, auth badge, per-platform config input, and for unauthenticated platforms: **「Agent-Reach 登录」** button + **「同步登录态」** button showing honest display/setup feedback; primary button **「完成引导并启动抓取与编译」** calling `/api/v1/pipeline/start` with `mark_wizard_completed: true` and invoking `onCompleteToProgress()`.
  - Refactor `web/src/pages/OnboardingPage.tsx` to render `<OnboardingWizardFlow mode="manage" ... />` above the personal drafts review/confirm editor (`methodology`, `worldview`, `focus` — noting Stage A vs Stage B generation timing).
  - In `web/src/App.tsx`: query `/api/v1/onboarding/wizard` on mount; if `shouldAutoEnterWizard(...)`, render the focused 3-step Wizard screen with「跳过进入工作区」escape hatch; completing Step 3 switches directly to `/progress`.

- [ ] **Step 4: Run frontend test & typecheck**

Run: `PATH="$PWD/3rd/runtime/node/bin:$PATH" npm --prefix web run test && PATH="$PWD/3rd/runtime/node/bin:$PATH" npm --prefix web run typecheck`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add web/src/api/deepLink.ts web/src/components/OnboardingWizardFlow.tsx web/src/pages/OnboardingPage.tsx web/src/App.tsx web/src/styles/tokens.css web/src/__tests__/wizard-progress.test.ts
git commit -m "feat(web): add 3-step first-run wizard and redesign onboarding flow"
```

---

### Task 7: New Top-Level Tab「运行进度」(`ProgressPage.tsx`), Horizontal Bar Meters & Full Verification

**Files:**
- Create: `web/src/pages/ProgressPage.tsx`
- Modify: `web/src/pages/TodayReadingPage.tsx`
- Modify: `web/src/App.tsx`
- Modify: `web/src/styles/tokens.css`
- Modify: `web/src/__tests__/wizard-progress.test.ts`

**Interfaces:**
- Consumes: `GET /api/v1/pipeline/status`, `POST /api/v1/pipeline/resume`, `POST /api/v1/pipeline/checkpoints/retry`, `GET /api/v1/jobs/stream` SSE (`pipeline_progress`, `pipeline_stage`, `pipeline_checkpoint`)
- Produces:
  - Top-level 5th nav tab `["progress", "运行进度"]` -> `<ProgressPage />`
  - Pure helper `computeBarSegments(done: number, failed: number, total: number) -> { donePct: number; failedPct: number; pctLabel: number }`

- [ ] **Step 1: Add failing horizontal bar calculation tests to `web/src/__tests__/wizard-progress.test.ts`**

```ts
describe("computeBarSegments", () => {
  it("computes clamped percentages for horizontal crawl/compile bars", () => {
    expect(computeBarSegments(0, 0, 0)).toEqual({ donePct: 0, failedPct: 0, pctLabel: 0 });
    expect(computeBarSegments(6, 2, 10)).toEqual({ donePct: 60, failedPct: 20, pctLabel: 80 });
    expect(computeBarSegments(12, 1, 10)).toEqual({ donePct: 100, failedPct: 0, pctLabel: 100 });
  });
});
```

- [ ] **Step 2: Run Vitest to verify it fails**

Run: `PATH="$PWD/3rd/runtime/node/bin:$PATH" npm --prefix web run test`
Expected: FAIL (`computeBarSegments` not exported)

- [ ] **Step 3: Implement `ProgressPage.tsx`, wire 5th top-level tab in `App.tsx`, and add horizontal bar CSS in `tokens.css`**

  - Create `web/src/pages/ProgressPage.tsx`:
    - Subscribes to `/api/v1/jobs/stream` via `EventSource` (`apiClient.downloadUrl("/api/v1/jobs/stream")`) with throttled refresh + 5s fallback polling while active.
    - **Top status strip**: Run ID, status badge (`运行中` / `等待媒体配置` / `已从断点自动恢复` / `已完成` / `含失败项`), actions (`从断点恢复`, `重试全部失败项`, `刷新`).
    - **5-stage pipeline strip**: `① 个人导入` → `② 方法论/世界观` → `③ 媒体抓取` → `④ 当前关注` → `⑤ Wiki 编译` with clear serial/parallel tags and live statuses.
    - **Two prominent horizontal bar meters (`平放的柱状进度条`)**:
      - **抓取进度条（Crawl · 串行限速）**: wide horizontal stacked bar (`donePct` accent/ok fill + `failedPct` warn/danger fill on muted track) with `done / total (XX%)`, plus compact per-source mini horizontal bars (RSS / 知乎 / 微博 / X / YouTube / HN).
      - **编译进度条（Compile · 4 路并行）**: wide horizontal stacked bar with `done / total (XX%)`, plus compact sub-stage mini horizontal bars (文档评分 / 事实抽取 / 专题 Wiki 编译).
    - **Checkpoint Ledger**: filter chips (`全部` / `失败` / `进行中` / `已完成`) + lane filter (`全部` / `导入` / `抓取` / `编译` / `草案`), showing item title/key, source, stage, status, retry count, error message, and per-row「重试」button calling `/api/v1/pipeline/checkpoints/retry`.
  - In `web/src/pages/TodayReadingPage.tsx`: add a clean sub-tab switcher (`已入库推荐` | `RSS 标题流 (N)`) powered by `GET /api/v1/rss/entries` (with source filter & keyword search); clicking any RSS headline calls `POST /api/v1/rss/entries/{id}/open` (showing loading indicator while fetching on-demand), marks it `已入库`, and immediately opens the formatted article in `MarkdownView`!
  - Wire `["progress", "运行进度"]` in `web/src/App.tsx` top nav and main router.
  - Add `.hbar-track`, `.hbar-fill-ok`, `.hbar-fill-err`, `.stage-strip`, `.wizard-stepper` styles to `web/src/styles/tokens.css`.

- [ ] **Step 4: Run full frontend & backend test suites + production Vite build**

Run:
```bash
PATH="$PWD/3rd/runtime/node/bin:$PATH" npm --prefix web run test && \
PATH="$PWD/3rd/runtime/node/bin:$PATH" npm --prefix web run build && \
3rd/runtime/venv/bin/pytest -m "not live" -q
```
Expected: All Vitest tests pass, `tsc --noEmit` + Vite build clean (`src/doraku/api/static/` rebuilt), and full offline Pytest suite passes with 0 failures.

- [ ] **Step 5: Commit**

```bash
git add web/src/pages/ProgressPage.tsx web/src/App.tsx web/src/styles/tokens.css web/src/__tests__/wizard-progress.test.ts
git commit -m "feat(web): add top-level progress tab with horizontal crawl/compile bar meters"
```
