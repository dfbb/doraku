from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from doraku.agent.chat import ChatService
from doraku.agent.pi_config import sync_builtin_skills, write_pi_models_json
from doraku.agent.pi_rpc import PiRpcClient, PiSandboxPolicy
from doraku.agent.works import WorkService
from doraku.api.auth import generate_session_token
from doraku.api.deps import DorakuContainer
from doraku.api.routers import (
    chat_works,
    feed,
    jobs_logs,
    onboarding,
    proposals,
    sources_m2,
    system,
    widgets,
    wiki,
)
from doraku.config import DorakuConfig
from doraku.daemon.jobs import JobContext, JobEventBus, JobPhase, JobRunner
from doraku.daemon.scheduler import DaemonScheduler
from doraku.ingest.cookies import SUPPORTED_COOKIE_PLATFORMS, CookieStore
from doraku.ingest.dedup import ingest_document
from doraku.ingest.plugins.base import AgentReachAdapter
from doraku.ingest.plugins.bookmarks import create_bookmark_plugins, sync_bookmark_source
from doraku.ingest.plugins.rss import RssSourcePlugin
from doraku.ingest.search import ActiveSearchPlugin, run_active_search
from doraku.llm.cold_start import run_cold_start_synthesis
from doraku.llm.proposals import generate_proposals_for_documents
from doraku.llm.rating import rate_document, screen_rss_items
from doraku.llm.recommend import build_today_recommendations
from doraku.llm.router import LLMRouter
from doraku.llm.search_queries import SearchQueryPlan
from doraku.llm.wiki_compiler import compile_documents_incrementally
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file

_TOKEN_META_RE = re.compile(
    r'(<meta\s+name=["\']doraku-token["\']\s+content=["\'])[^"\']*(["\'])',
    re.IGNORECASE,
)


def _default_pi_factory(cfg: DorakuConfig, logger: StructuredLogger) -> Callable[[PiSandboxPolicy], PiRpcClient]:
    def _build(sandbox: PiSandboxPolicy) -> PiRpcClient:
        return PiRpcClient(
            pi_bin=cfg.resolved_pi_bin(),
            pi_config_dir=cfg.resolved_pi_config_dir(),
            sandbox=sandbox,
            logger=logger,
        )

    return _build


def _register_job_handlers(container: DorakuContainer) -> None:
    async def handle_onboarding_cold_start(ctx: JobContext) -> dict[str, Any]:
        ctx.update_progress(1, 3, "Generating personal drafts from self blocks")
        with container.db.connect() as conn:
            self_block_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM documents d
                    JOIN doc_blocks b
                      ON b.doc_id = d.id AND b.version = d.current_version
                    WHERE d.is_self = 1 AND b.speaker_role = 'self'
                    """
                ).fetchone()[0]
            )
            self_doc_count = int(
                conn.execute("SELECT COUNT(*) FROM documents WHERE is_self = 1").fetchone()[0]
            )
            rss_names = [
                str(r["name"])
                for r in conn.execute(
                    "SELECT name FROM sources WHERE plugin_id = 'rss' AND enabled = 1 ORDER BY name LIMIT 12"
                ).fetchall()
            ]

        notice = ""
        if self_block_count > 0:
            drafts = await run_cold_start_synthesis(container.coord, container.llm_router)
        else:
            notice = (
                "尚未检测到本人公开表达文稿（is_self=true），已生成可编辑初始草案；"
                "上传个人演讲、采访或思考笔记后可再次点击冷启动进行自动归纳。"
            )
            container.logger.log("INFO", "daemon.onboarding", notice, job_id=ctx.job_id)
            starter_defs = {
                "methodology": (
                    "wiki/me/methodology.md",
                    "我的方法论",
                    "# 我的方法论（初始草案）\n\n> 尚未导入个人文稿，可直接在此手工编辑，或上传演讲/采访后重新运行冷启动自动归纳。\n",
                ),
                "worldview": (
                    "wiki/me/worldview.md",
                    "我的世界观",
                    "# 我的世界观（初始草案）\n\n> 尚未导入个人文稿，可直接在此手工编辑，或上传演讲/采访后重新运行冷启动自动归纳。\n",
                ),
                "focus": (
                    "wiki/me/focus.md",
                    "我目前关注的问题",
                    "# 我目前关注的问题\n\n"
                    "## long_term（长期核心关注）\n- _(请填写或导入个人文稿后自动归纳)_\n\n"
                    "## current_focus（近期高优关注）\n"
                    + ("\n".join(f"- {n}" for n in rss_names[:8]) if rss_names else "- _(请填写当前重点关注问题)_")
                    + "\n\n## occasional（偶发跟踪）\n- _(暂无)_\n\n## paused（已暂停/冷处理）\n- _(暂无)_\n",
                ),
            }
            drafts = {}
            for kind, (rel_path, title, body) in starter_defs.items():
                abs_path = container.coord.vault_dir / rel_path
                if not abs_path.exists():
                    container.coord.save_wiki_page(
                        rel_path,
                        {"id": f"me_{kind}", "title": title, "status": "draft"},
                        body,
                        validate_refs=False,
                        log_event=("draft_init", kind),
                    )
                drafts[kind] = abs_path

        ctx.update_progress(2, 3, "Polling and screening initial RSS candidates")
        rss_res = await container.rss_plugin.list_new_items(cursor=None)
        candidates = rss_res.items[:300]
        focus_path = drafts["focus"]
        focus_text = parse_markdown_file(focus_path).body if focus_path.exists() else ""
        selected_items = (
            await screen_rss_items(candidates, container.llm_router, focus_text, max_selected=40)
            if candidates
            else []
        )
        ingested_ids: list[str] = []
        for item in selected_items[:20]:
            fetched = await container.rss_plugin.fetch_item_content(item)
            if fetched.outcome.value == "content_fetch_failed":
                continue
            r = ingest_document(
                container.coord,
                title=fetched.title or item.title,
                body=fetched.body or item.summary or item.title,
                source_type="rss",
                channel="rss",
                origin_ref=item.source_id or item.url,
                author=fetched.author or item.author,
                published_at=fetched.published_at or item.published_at,
                canonical_url=fetched.canonical_url or item.url,
            )
            ingested_ids.append(r.doc_id)
            await rate_document(container.coord, container.llm_router, r.doc_id)
        ctx.update_progress(3, 3, "Cold start complete")
        return {
            "drafts": {k: str(v) for k, v in drafts.items()},
            "personal_docs_found": self_doc_count,
            "self_blocks_found": self_block_count,
            "notice": notice,
            "rss_discovered": len(candidates),
            "rss_selected": len(selected_items),
            "rss_ingested": len(ingested_ids),
        }

    async def handle_daily_rss(ctx: JobContext) -> dict[str, Any]:
        import json as _json

        source_id_filter = str(ctx.payload.get("source_id") or "").strip()
        source_ids = [source_id_filter] if source_id_filter else None
        list_res = await container.rss_plugin.list_new_items(cursor="existing", source_ids=source_ids)
        total = len(list_res.items)
        ingested_ids: list[str] = []
        source_first_ext: dict[str, str] = {}
        source_failed: set[str] = set()

        for idx, item in enumerate(list_res.items, start=1):
            if item.source_id and item.source_id not in source_first_ext:
                source_first_ext[item.source_id] = item.external_id
            item_key = item.external_id
            if ctx.is_phase_done(item_key, JobPhase.CONVERTED):
                continue

            if not ctx.is_phase_done(item_key, JobPhase.FETCHED):
                fetched = await container.rss_plugin.fetch_item_content(item)
                if fetched.outcome.value == "content_fetch_failed":
                    ctx.mark_item_retry_pending(item_key, JobPhase.FETCHED, fetched.error)
                    if item.source_id:
                        source_failed.add(item.source_id)
                    continue
                fetched_payload = {
                    "title": fetched.title or item.title,
                    "body": fetched.body or item.summary or item.title,
                    "author": fetched.author or item.author,
                    "published_at": fetched.published_at or item.published_at,
                    "canonical_url": fetched.canonical_url or item.url,
                }
                ctx.mark_phase_done(item_key, JobPhase.FETCHED, fetched_payload)
            else:
                with container.db.connect() as conn:
                    row = conn.execute(
                        "SELECT detail_json FROM job_items WHERE job_id = ? AND item_key = ? AND phase = ?",
                        (ctx.job_id, item_key, JobPhase.FETCHED.value),
                    ).fetchone()
                cached_detail = _json.loads(str(row["detail_json"])) if row and row["detail_json"] else {}
                fetched_payload = {
                    "title": cached_detail.get("title") or item.title,
                    "body": cached_detail.get("body") or item.summary or item.title,
                    "author": cached_detail.get("author") or item.author,
                    "published_at": cached_detail.get("published_at") or item.published_at,
                    "canonical_url": cached_detail.get("canonical_url") or item.url,
                }

            res = ingest_document(
                container.coord,
                title=str(fetched_payload["title"]),
                body=str(fetched_payload["body"]),
                source_type="rss",
                channel="rss",
                origin_ref=item.source_id or item.url,
                author=str(fetched_payload["author"] or ""),
                published_at=fetched_payload["published_at"],
                canonical_url=str(fetched_payload["canonical_url"] or ""),
            )
            ctx.mark_phase_done(item_key, JobPhase.CONVERTED, {"doc_id": res.doc_id})
            ingested_ids.append(res.doc_id)
            ctx.update_progress(idx, total, f"Synced {idx}/{total}")

        for src_id, first_ext in source_first_ext.items():
            if src_id not in source_failed:
                container.rss_plugin.commit_source_cursor(src_id, first_ext)

        return {"outcome": list_res.outcome.value, "ingested": len(ingested_ids), "errors": len(list_res.errors)}

    async def handle_daily_digest(ctx: JobContext) -> dict[str, Any]:
        container.coord.reconcile_external_edits()
        with container.db.connect() as conn:
            unrated = [
                str(r["id"])
                for r in conn.execute(
                    """
                    SELECT d.id FROM documents d
                    LEFT JOIN ratings r ON r.doc_id = d.id
                    WHERE d.is_self = 0 AND r.doc_id IS NULL
                    ORDER BY d.created_at DESC LIMIT 30
                    """
                ).fetchall()
            ]
        for doc_id in unrated:
            await rate_document(container.coord, container.llm_router, doc_id)
        recs = await build_today_recommendations(
            container.coord,
            container.llm_router,
            timezone_name=container.cfg.timezone,
        )
        compiled = await compile_documents_incrementally(container.coord, container.llm_router, unrated)
        props = await generate_proposals_for_documents(container.coord, container.llm_router, unrated)
        return {
            "rated": len(unrated),
            "recommendations": len(recs),
            "compiled": compiled,
            "proposals": len(props),
        }

    async def handle_daily_bookmarks(ctx: JobContext) -> dict[str, Any]:
        results: dict[str, Any] = {}
        enabled_map = {p["plugin_id"]: p["enabled"] for p in container.registry.list_plugins()}
        for pid in SUPPORTED_COOKIE_PLATFORMS:
            if not enabled_map.get(pid, False):
                continue
            plugin = container.registry.get_source(pid)
            if plugin is None:
                continue
            results[pid] = await sync_bookmark_source(container.coord, container.db, plugin, ctx=ctx)
        return {"platforms": results, "synced_count": sum(int(v.get("ingested", 0)) for v in results.values())}

    async def handle_active_search(ctx: JobContext) -> dict[str, Any]:
        if ctx.payload.get("scheduled_for"):
            enabled_map = {p["plugin_id"]: p["enabled"] for p in container.registry.list_plugins()}
            if not enabled_map.get("active_search", True):
                return {"skipped": True, "reason": "active_search plugin disabled"}
        raw_queries = ctx.payload.get("queries")
        custom_plans: list[SearchQueryPlan] | None = None
        if isinstance(raw_queries, list):
            custom_plans = [
                SearchQueryPlan(
                    platform=q["platform"],
                    query=str(q["query"]),
                    intent=str(q.get("intent") or "explore"),
                    target_ref=str(q.get("target_ref") or ""),
                    rationale=str(q.get("rationale") or ""),
                )
                for q in raw_queries
            ]
        return await run_active_search(
            container.coord,
            container.llm_router,
            container.active_search_plugin,
            platforms=ctx.payload.get("platforms"),
            custom_queries=custom_plans,
            limit_per_query=int(ctx.payload.get("limit_per_query") or 5),
            rate_new=bool(ctx.payload.get("rate_new", True)),
        )

    async def handle_sync_source(ctx: JobContext) -> dict[str, Any]:
        source_id = str(ctx.payload.get("source_id") or "").strip()
        if source_id == "active_search":
            return await handle_active_search(ctx)
        if source_id in SUPPORTED_COOKIE_PLATFORMS:
            plugin = container.registry.get_source(source_id)
            if plugin is not None:
                return await sync_bookmark_source(container.coord, container.db, plugin, ctx=ctx)
        return await handle_daily_rss(ctx)

    container.runner.register_handler("onboarding_cold_start", handle_onboarding_cold_start)
    container.runner.register_handler("daily_rss", handle_daily_rss)
    container.runner.register_handler("daily_bookmarks", handle_daily_bookmarks)
    container.runner.register_handler("daily_search", handle_active_search)
    container.runner.register_handler("active_search", handle_active_search)
    container.runner.register_handler("daily_digest", handle_daily_digest)
    container.runner.register_handler("sync_source", handle_sync_source)


def create_app(
    cfg: DorakuConfig,
    *,
    llm_router: Any | None = None,
    pi_factory: Callable[[PiSandboxPolicy], Any] | None = None,
    static_dir: Path | None = None,
    enable_scheduler_loop: bool = True,
    acquire_lock: bool = True,
) -> FastAPI:
    db = Database(cfg.db_path)
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db)
    logger = StructuredLogger(cfg.logs_dir, retention_days=cfg.log_retention_days, mirror_stdout=False)
    event_bus = JobEventBus()
    runner = JobRunner(db, logger, event_bus)
    scheduler = DaemonScheduler(
        db,
        runner,
        timezone_name=cfg.timezone,
        daily_hour=cfg.daily_schedule_hour,
        daily_minute=cfg.daily_schedule_minute,
    )
    registry = PluginRegistry(db)
    resolved_router = llm_router or LLMRouter(cfg, cfg.runtime_dir, logger)
    rss_plugin = RssSourcePlugin(db, logger)
    cookie_fallback_env = os.environ.get("DORAKU_COOKIE_FILE", "").strip()
    cookie_store = CookieStore(
        cfg.state_dir,
        fallback_cookie_file=Path(cookie_fallback_env) if cookie_fallback_env else None,
    )
    agent_reach_adapter = AgentReachAdapter(cfg.resolved_agent_reach_home(), logger)
    active_search_plugin = ActiveSearchPlugin(agent_reach_adapter, logger)
    bookmark_plugins = create_bookmark_plugins(
        db,
        cookie_store,
        registry,
        logger,
        agent_reach=agent_reach_adapter,
    )
    resolved_pi_factory = pi_factory or _default_pi_factory(cfg, logger)
    default_ep = cfg.strong_models.get(cfg.strong_default_model)
    default_provider = default_ep.provider_name if default_ep else "sudocode-claude"
    model_providers = {k: v.provider_name for k, v in cfg.strong_models.items() if v.provider_name}

    work_service = WorkService(
        coord,
        resolved_pi_factory,
        logger,
        default_provider=default_provider,
        default_model=cfg.strong_default_model,
        model_providers=model_providers,
    )
    chat_service = ChatService(
        coord,
        db,
        resolved_pi_factory,
        logger,
        default_provider=default_provider,
        default_model=cfg.strong_default_model,
        model_providers=model_providers,
    )
    container = DorakuContainer(
        cfg=cfg,
        db=db,
        coord=coord,
        logger=logger,
        event_bus=event_bus,
        runner=runner,
        scheduler=scheduler,
        registry=registry,
        llm_router=resolved_router,
        rss_plugin=rss_plugin,
        cookie_store=cookie_store,
        active_search_plugin=active_search_plugin,
        work_service=work_service,
        chat_service=chat_service,
    )
    _register_job_handlers(container)

    resolved_static = static_dir or (Path(__file__).resolve().parent / "static")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        coord.ensure_vault_layout()
        db.init_schema()
        if acquire_lock:
            coord.acquire_process_lock()
        token = generate_session_token(cfg.state_dir)
        container.session_token = token
        app.state.session_token = token
        app.state.container = container

        sync_builtin_skills(cfg.vault_dir, cfg.resolved_builtin_skills_dir())
        write_pi_models_json(cfg, cfg.resolved_pi_config_dir())

        registry.register_source(rss_plugin, initial_status="ready", default_enabled=True)
        for bm_plugin in bookmark_plugins:
            st = cookie_store.platform_status(bm_plugin.plugin_id)
            init_status = "ready" if st["has_auth"] else "auth_required"
            registry.register_source(bm_plugin, initial_status=init_status, default_enabled=False)
        registry.register_source(active_search_plugin, initial_status="ready", default_enabled=True)
        registry.register_widget("today_reading", "Today Reading Widget", stage="M3")
        registry.register_widget("pending_proposals", "Pending Proposals Widget", stage="M3")

        runner.recover_interrupted_jobs()
        scheduler.seed_default_schedules()

        bg_task: asyncio.Task[None] | None = None
        if enable_scheduler_loop:
            async def _loop() -> None:
                while True:
                    try:
                        scheduler.check_due_schedules()
                        await runner.run_until_idle()
                    except Exception as exc:
                        logger.log("ERROR", "daemon.loop", f"scheduler loop error: {exc}")
                    await asyncio.sleep(60.0)

            bg_task = asyncio.create_task(_loop())

        logger.log("INFO", "api.app", "doraku daemon started", detail={"host": cfg.host, "port": cfg.port})
        try:
            yield
        finally:
            if bg_task is not None:
                bg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bg_task
            if acquire_lock:
                coord.release_process_lock()
            logger.log("INFO", "api.app", "doraku daemon stopped")

    app = FastAPI(title="Doraku Research & Writing Workbench", version="0.1.0", lifespan=lifespan)

    app.include_router(system.router)
    app.include_router(sources_m2.router)
    app.include_router(onboarding.router)
    app.include_router(feed.router)
    app.include_router(wiki.router)
    app.include_router(proposals.router)
    app.include_router(chat_works.router)
    app.include_router(jobs_logs.router)
    app.include_router(widgets.router)

    assets_dir = resolved_static / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def _render_spa_html(request: Request) -> HTMLResponse:
        index_html = resolved_static / "index.html"
        if not index_html.exists():
            return HTMLResponse(
                "<!doctype html><html><head><meta name='doraku-token' content='"
                + getattr(request.app.state, "session_token", "")
                + "'></head><body><h1>Doraku API Online</h1><p>Build web/ to serve WebGUI.</p></body></html>"
            )
        raw = index_html.read_text(encoding="utf-8")
        tok = getattr(request.app.state, "session_token", "")
        if _TOKEN_META_RE.search(raw):
            injected = _TOKEN_META_RE.sub(rf"\g<1>{tok}\g<2>", raw, count=1)
        else:
            injected = raw.replace(
                "</head>",
                f'<meta name="doraku-token" content="{tok}"></head>',
                1,
            )
        return HTMLResponse(injected)

    @app.get("/", include_in_schema=False)
    async def spa_root(request: Request) -> HTMLResponse:
        return _render_spa_html(request)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str, request: Request):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        candidate = (resolved_static / full_path).resolve()
        if (
            resolved_static.exists()
            and resolved_static.resolve() in candidate.parents
            and candidate.is_file()
        ):
            from fastapi.responses import FileResponse

            return FileResponse(candidate)
        return _render_spa_html(request)

    return app
