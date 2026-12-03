from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from doraku.daemon.jobs import JobEventBus
from doraku.ingest.files import import_uploaded_file
from doraku.ingest.personal import import_personal_file, scan_personal_directory
from doraku.ingest.plugins.base import ItemRef, ListResult, SyncOutcome
from doraku.ingest.plugins.bookmarks import (
    _mark_source_health,
    commit_bookmark_cursor,
    localize_and_ingest_bookmark_item,
    read_source_cursor,
)
from doraku.ingest.plugins.rss import RssSourcePlugin, upsert_rss_entries
from doraku.llm.cold_start import (
    synthesize_current_focus_draft,
    synthesize_personal_core_drafts,
)
from doraku.llm.focus_classifier import classify_documents_for_focus_items
from doraku.llm.proposals import generate_proposals_for_documents
from doraku.llm.rating import rate_document
from doraku.llm.recommend import build_today_recommendations
from doraku.llm.router import bind_llm_usage_context
from doraku.llm.wiki_compiler import (
    _safe_topic_slug,
    compile_single_topic,
    extract_single_document,
)
from doraku.observability.logger import StructuredLogger, _redact_string
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import new_id

_SOURCE_ORDER = ("rss", "zhihu", "weibo", "x", "youtube", "hackernews")
_PROGRESS_EMIT_INTERVAL_SEC = 0.12


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_error(exc: Exception | str) -> str:
    return _redact_string(str(exc))[:400]


def _order_sources(sources: list[str]) -> list[str]:
    cleaned = [str(s).strip().lower() for s in sources if str(s).strip() and str(s).strip().lower() != "active_search"]
    unique = list(dict.fromkeys(cleaned))
    rank = {name: idx for idx, name in enumerate(_SOURCE_ORDER)}
    return sorted(unique, key=lambda name: (rank.get(name, len(_SOURCE_ORDER)), unique.index(name)))


def _serialize_item_ref(item: ItemRef) -> dict[str, Any]:
    return {
        "external_id": item.external_id,
        "title": item.title,
        "url": item.url,
        "source_id": item.source_id,
        "published_at": item.published_at,
        "summary": item.summary,
        "author": item.author,
        "metadata": dict(item.metadata or {}),
    }


def _deserialize_item_ref(raw: dict[str, Any]) -> ItemRef:
    return ItemRef(
        external_id=str(raw.get("external_id") or ""),
        title=str(raw.get("title") or ""),
        url=str(raw.get("url") or ""),
        source_id=str(raw.get("source_id") or ""),
        published_at=raw.get("published_at"),
        summary=str(raw.get("summary") or ""),
        author=str(raw.get("author") or ""),
        metadata=dict(raw.get("metadata") or {}),
    )


async def call_rss_list_all(
    rss_plugin: Any,
    *,
    cursor: str | None = None,
    source_ids: list[str] | None = None,
) -> ListResult:
    """Invoke rss_plugin.list_new_items requesting all_entries=True when supported."""
    sig = inspect.signature(rss_plugin.list_new_items)
    kwargs: dict[str, Any] = {}
    if "source_ids" in sig.parameters:
        kwargs["source_ids"] = source_ids
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if "all_entries" in sig.parameters or has_var_kw:
        kwargs["all_entries"] = True
    return await rss_plugin.list_new_items(cursor, **kwargs)


class PipelineOrchestrator:
    """Dual-lane pipeline orchestrator: serial Crawl + 4-way parallel Import/Compute + durable checkpoints."""

    def __init__(
        self,
        db: Database,
        coord: StorageCoordinator,
        logger: StructuredLogger,
        event_bus: JobEventBus,
        registry: PluginRegistry,
        rss_plugin: RssSourcePlugin,
        llm_router: Any,
        *,
        crawl_lock: asyncio.Lock | None = None,
        max_concurrency: int = 4,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.db = db
        self.coord = coord
        self.logger = logger
        self.event_bus = event_bus
        self.registry = registry
        self.rss_plugin = rss_plugin
        self.llm_router = llm_router
        self.crawl_lock = crawl_lock or asyncio.Lock()
        self.max_concurrency = max(1, int(max_concurrency))
        self.timezone_name = timezone_name

        self._personal_tasks: dict[str, asyncio.Task[None]] = {}
        self._media_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_resume_tasks: set[asyncio.Task[Any]] = set()
        self._stage_a_events: dict[str, asyncio.Event] = {}
        self._last_progress_emit: dict[str, float] = {}
        if hasattr(self.llm_router, "add_usage_listener"):
            self.llm_router.add_usage_listener(self._on_llm_usage_event)

    def _on_llm_usage_event(self, event: dict[str, Any]) -> None:
        run_id = str(event.get("run_id") or "").strip()
        if not run_id:
            return
        try:
            self._sync_run_counters(run_id, force_emit=True)
        except Exception:
            pass

    def _query_llm_telemetry(self, run_id: str | None) -> dict[str, Any]:
        default_model = ""
        if hasattr(self.llm_router, "active_model_for_run"):
            try:
                default_model = str(self.llm_router.active_model_for_run(run_id) or "")
            except Exception:
                default_model = ""
        elif hasattr(self.llm_router, "cfg") and getattr(self.llm_router.cfg, "batch_model", None) is not None:
            default_model = str(self.llm_router.cfg.batch_model.llm_model or "")

        run_prompt = 0
        run_completion = 0
        run_total = 0
        run_calls = 0
        run_duration_ms = 0
        latest_model = ""
        latest_tps = 0.0
        hist_prompt = 0
        hist_completion = 0
        hist_total = 0
        hist_calls = 0

        with self.db.connect() as conn:
            hist_row = conn.execute(
                """
                SELECT COALESCE(SUM(prompt_tokens), 0) AS p,
                       COALESCE(SUM(completion_tokens), 0) AS c,
                       COALESCE(SUM(total_tokens), 0) AS t,
                       COUNT(*) AS n
                FROM llm_usage
                """
            ).fetchone()
            if hist_row is not None:
                hist_prompt = int(hist_row["p"] or 0)
                hist_completion = int(hist_row["c"] or 0)
                hist_total = int(hist_row["t"] or 0)
                hist_calls = int(hist_row["n"] or 0)

            if run_id:
                run_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(prompt_tokens), 0) AS p,
                           COALESCE(SUM(completion_tokens), 0) AS c,
                           COALESCE(SUM(total_tokens), 0) AS t,
                           COALESCE(SUM(duration_ms), 0) AS d,
                           COUNT(*) AS n
                    FROM llm_usage
                    WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchone()
                if run_row is not None:
                    run_prompt = int(run_row["p"] or 0)
                    run_completion = int(run_row["c"] or 0)
                    run_total = int(run_row["t"] or 0)
                    run_duration_ms = int(run_row["d"] or 0)
                    run_calls = int(run_row["n"] or 0)
                latest = conn.execute(
                    "SELECT model, tps FROM llm_usage WHERE run_id = ? ORDER BY id DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                if latest is not None:
                    latest_model = str(latest["model"] or "")
                    latest_tps = round(float(latest["tps"] or 0.0), 1)
            else:
                latest = conn.execute(
                    "SELECT model, tps FROM llm_usage ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if latest is not None:
                    latest_model = str(latest["model"] or "")
                    latest_tps = round(float(latest["tps"] or 0.0), 1)

        avg_basis = run_completion if run_completion > 0 else run_total
        avg_tps = round(avg_basis / max(0.001, run_duration_ms / 1000.0), 1) if (avg_basis > 0 and run_duration_ms > 0) else 0.0
        return {
            "model": latest_model or default_model,
            "tps": latest_tps,
            "avg_tps": avg_tps,
            "run_prompt_tokens": run_prompt,
            "run_completion_tokens": run_completion,
            "run_total_tokens": run_total,
            "run_calls": run_calls,
            "history_prompt_tokens": hist_prompt,
            "history_completion_tokens": hist_completion,
            "history_total_tokens": hist_total,
            "history_calls": hist_calls,
        }

    def has_unfinished_runs(self) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM pipeline_runs WHERE status = 'running' LIMIT 1"
            ).fetchone()
        return row is not None

    def _get_run_row(self, run_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM pipeline_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown pipeline run: {run_id}")
        return dict(row)

    def _get_latest_run_row(self) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM pipeline_runs ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row is not None else None

    def _update_run_config(self, run_id: str, **updates: Any) -> dict[str, Any]:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            row = conn.execute("SELECT config_json FROM pipeline_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown pipeline run: {run_id}")
            cfg = json.loads(str(row["config_json"] or "{}"))
            cfg.update(updates)
            conn.execute(
                "UPDATE pipeline_runs SET config_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(cfg, ensure_ascii=False), now, run_id),
            )
        return cfg

    def _set_run_stage(
        self,
        run_id: str,
        current_stage: str,
        *,
        status: str | None = None,
        finished: bool = False,
        error_msg: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        clauses = ["current_stage = ?", "updated_at = ?"]
        params: list[Any] = [current_stage, now]
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if finished:
            clauses.append("finished_at = ?")
            params.append(now)
        if error_msg is not None:
            clauses.append("error_msg = ?")
            params.append(_safe_error(error_msg))
        params.append(run_id)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE pipeline_runs SET {', '.join(clauses)} WHERE id = ?", tuple(params))

        self.event_bus.publish(
            {
                "event": "pipeline_stage",
                "run_id": run_id,
                "stage": current_stage,
                "status": status or "running",
            }
        )

    def _seed_checkpoint(
        self,
        run_id: str,
        lane: str,
        stage: str,
        item_key: str,
        *,
        source_id: str = "",
        status: str = "pending",
        detail: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_checkpoints(
                    run_id, lane, stage, item_key, source_id, status,
                    detail_json, error_msg, retry_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '', 0, ?)
                ON CONFLICT(run_id, stage, item_key) DO NOTHING
                """,
                (
                    run_id,
                    lane,
                    stage,
                    item_key,
                    source_id,
                    status,
                    json.dumps(detail or {}, ensure_ascii=False),
                    now,
                ),
            )

    def _get_checkpoint(self, run_id: str, stage: str, item_key: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM pipeline_checkpoints WHERE run_id = ? AND stage = ? AND item_key = ?",
                (run_id, stage, item_key),
            ).fetchone()
        return dict(row) if row is not None else None

    def _update_checkpoint(
        self,
        run_id: str,
        lane: str,
        stage: str,
        item_key: str,
        *,
        source_id: str = "",
        status: str,
        detail: dict[str, Any] | None = None,
        error_msg: str = "",
        increment_retry: bool = False,
        emit_event: bool = True,
    ) -> None:
        now = _utc_now_iso()
        safe_err = _safe_error(error_msg) if error_msg else ""
        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT detail_json, retry_count FROM pipeline_checkpoints WHERE run_id = ? AND stage = ? AND item_key = ?",
                (run_id, stage, item_key),
            ).fetchone()
            merged_detail: dict[str, Any] = {}
            retry_count = 0
            if existing is not None:
                merged_detail = json.loads(str(existing["detail_json"] or "{}"))
                retry_count = int(existing["retry_count"] or 0)
            if detail:
                merged_detail.update(detail)
            if increment_retry:
                retry_count += 1
            conn.execute(
                """
                INSERT INTO pipeline_checkpoints(
                    run_id, lane, stage, item_key, source_id, status,
                    detail_json, error_msg, retry_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, stage, item_key) DO UPDATE SET
                    lane = excluded.lane,
                    source_id = CASE WHEN excluded.source_id != '' THEN excluded.source_id ELSE pipeline_checkpoints.source_id END,
                    status = excluded.status,
                    detail_json = excluded.detail_json,
                    error_msg = excluded.error_msg,
                    retry_count = excluded.retry_count,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    lane,
                    stage,
                    item_key,
                    source_id,
                    status,
                    json.dumps(merged_detail, ensure_ascii=False),
                    safe_err,
                    retry_count,
                    now,
                ),
            )
        if emit_event:
            self.event_bus.publish(
                {
                    "event": "pipeline_checkpoint",
                    "run_id": run_id,
                    "lane": lane,
                    "stage": stage,
                    "item_key": item_key,
                    "source_id": source_id,
                    "status": status,
                }
            )

    @staticmethod
    def _summarize_draft_core_progress(core_rows: list[Any]) -> tuple[int, int, int, bool, str]:
        done = 0
        total = 0
        failed = 0
        running = False
        phase = ""
        for cp in core_rows:
            raw_detail = cp["detail_json"] if "detail_json" in cp.keys() else "{}"
            try:
                detail = json.loads(str(raw_detail or "{}"))
                if not isinstance(detail, dict):
                    detail = {}
            except Exception:
                detail = {}
            step_total = max(1, int(detail.get("progress_total") or 1))
            status = str(cp["status"])
            if status in {"done", "skipped"}:
                step_done = step_total
            else:
                step_done = min(step_total, max(0, int(detail.get("progress_done") or 0)))
            total += step_total
            done += step_done
            if status == "failed":
                failed += 1
            if status == "running":
                running = True
            if detail.get("phase"):
                phase = str(detail["phase"])
        return done, total, failed, running, phase

    def _sync_run_counters(self, run_id: str, *, force_emit: bool = False) -> dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT lane, stage, status, detail_json FROM pipeline_checkpoints WHERE run_id = ?",
                (run_id,),
            ).fetchall()

            crawl_items = [r for r in rows if r["stage"] == "crawl_item"]
            crawl_total = len(crawl_items)
            crawl_done = sum(1 for r in crawl_items if r["status"] in {"done", "skipped"})
            crawl_failed = sum(1 for r in crawl_items if r["status"] == "failed")

            compile_items = [r for r in rows if r["lane"] == "compile"]
            core_items = [r for r in rows if r["stage"] == "draft_me_core"]
            focus_items = [r for r in rows if r["stage"] == "draft_focus"]
            me_core_done, me_core_total, me_core_failed, _, _ = self._summarize_draft_core_progress(core_items)
            focus_total = len(focus_items)
            focus_done = sum(1 for r in focus_items if r["status"] in {"done", "skipped"})
            focus_failed = sum(1 for r in focus_items if r["status"] == "failed")

            compile_total = len(compile_items) + me_core_total + focus_total
            compile_done = (
                sum(1 for r in compile_items if r["status"] in {"done", "skipped"})
                + me_core_done
                + focus_done
            )
            compile_failed = (
                sum(1 for r in compile_items if r["status"] == "failed")
                + me_core_failed
                + focus_failed
            )

            now = _utc_now_iso()
            conn.execute(
                """
                UPDATE pipeline_runs
                SET crawl_total = ?, crawl_done = ?, crawl_failed = ?,
                    compile_total = ?, compile_done = ?, compile_failed = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    crawl_total,
                    crawl_done,
                    crawl_failed,
                    compile_total,
                    compile_done,
                    compile_failed,
                    now,
                    run_id,
                ),
            )

        now_mono = time.monotonic()
        last_emit = self._last_progress_emit.get(run_id, 0.0)
        if force_emit or (now_mono - last_emit) >= _PROGRESS_EMIT_INTERVAL_SEC:
            self._last_progress_emit[run_id] = now_mono
            status_payload = self.get_status(run_id)
            self.event_bus.publish(
                {
                    "event": "pipeline_progress",
                    "run_id": run_id,
                    "status": status_payload["status"],
                    "current_stage": status_payload["current_stage"],
                    "stages": status_payload["stages"],
                    "crawl": status_payload["crawl"],
                    "compile": status_payload["compile"],
                }
            )
            return status_payload
        return {}

    def _ensure_stage_a_event(
        self,
        run_id: str,
        *,
        reset_pending: bool = False,
        set_immediately: bool = False,
    ) -> asyncio.Event:
        ev = self._stage_a_events.get(run_id)
        if ev is None or reset_pending:
            ev = asyncio.Event()
            self._stage_a_events[run_id] = ev
        if set_immediately:
            ev.set()
        return ev

    def _register_task(self, pool: dict[str, asyncio.Task[None]], run_id: str, task: asyncio.Task[None]) -> None:
        pool[run_id] = task

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            if pool.get(run_id) is done_task:
                pool.pop(run_id, None)

        task.add_done_callback(_cleanup)

    def start_personal_import(
        self,
        source_dir: Path,
        *,
        owner_names: list[str],
        run_id: str | None = None,
    ) -> str:
        """Scan source_dir (read-only), seed import + Stage A checkpoints, and start background execution."""
        active_personal = [rid for rid, t in self._personal_tasks.items() if not t.done()]
        if active_personal:
            raise RuntimeError(
                f"Personal import pipeline is already running (run_id={active_personal[0]})"
            )

        scanned = scan_personal_directory(source_dir)
        resolved_run_id = run_id or new_id("run_")
        now = _utc_now_iso()
        cfg = {
            "personal_docs_dir": str(Path(source_dir)),
            "owner_names": list(owner_names),
            "sources": [],
            "bookmark_max_per_source": 50,
            "auto_resumed": False,
            "stage_a_done": False,
            "media_started": False,
        }
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE pipeline_runs
                SET status = 'completed',
                    current_stage = CASE WHEN current_stage = 'awaiting_media' THEN 'completed' ELSE current_stage END,
                    finished_at = COALESCE(finished_at, ?),
                    updated_at = ?
                WHERE id != ? AND status = 'awaiting_media'
                """,
                (now, now, resolved_run_id),
            )
            existing = conn.execute("SELECT id FROM pipeline_runs WHERE id = ?", (resolved_run_id,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO pipeline_runs(
                        id, kind, status, config_json, current_stage,
                        created_at, started_at, updated_at
                    ) VALUES (?, 'onboarding', 'running', ?, 'import_personal', ?, ?, ?)
                    """,
                    (resolved_run_id, json.dumps(cfg, ensure_ascii=False), now, now, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE pipeline_runs
                    SET status = 'running', config_json = ?, current_stage = 'import_personal',
                        finished_at = NULL, error_msg = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(cfg, ensure_ascii=False), now, resolved_run_id),
                )

        for entry in scanned:
            self._seed_checkpoint(
                resolved_run_id,
                "import",
                "import_personal",
                entry["rel_path"],
                source_id="personal",
                status="pending",
                detail={
                    "abs_path": entry["abs_path"],
                    "rel_path": entry["rel_path"],
                    "source_type": entry["source_type"],
                    "size_bytes": entry["size_bytes"],
                    "title": Path(entry["rel_path"]).name,
                },
            )
        self._seed_checkpoint(
            resolved_run_id,
            "draft",
            "draft_me_core",
            "me_core",
            source_id="personal",
            status="pending",
            detail={"title": "方法论与世界观草案"},
        )
        self._sync_run_counters(resolved_run_id, force_emit=True)

        self._ensure_stage_a_event(resolved_run_id, reset_pending=True, set_immediately=False)
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._run_personal_and_stage_a(resolved_run_id, retry_failed=True))
        self._register_task(self._personal_tasks, resolved_run_id, task)
        return resolved_run_id

    def start_media_pipeline(
        self,
        *,
        sources: list[str],
        bookmark_max_per_source: int = 50,
        run_id: str | None = None,
    ) -> str:
        """Start or attach media crawl + Stage B focus + parallel Wiki compile pipeline."""
        ordered_sources = _order_sources(sources)
        max_items = max(1, int(bookmark_max_per_source))
        now = _utc_now_iso()

        target_row: dict[str, Any] | None = None
        if run_id is not None:
            target_row = self._get_run_row(run_id)
        else:
            with self.db.connect() as conn:
                found = conn.execute(
                    """
                    SELECT * FROM pipeline_runs
                    WHERE kind = 'onboarding' AND status IN ('running', 'awaiting_media')
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 1
                    """
                ).fetchone()
                if found is not None:
                    target_row = dict(found)

        if target_row is not None:
            resolved_run_id = str(target_row["id"])
            cfg = json.loads(str(target_row["config_json"] or "{}"))
            active_media = self._media_tasks.get(resolved_run_id)
            if active_media is not None and not active_media.done():
                existing_sources = _order_sources(list(cfg.get("sources") or []))
                if existing_sources == ordered_sources:
                    return resolved_run_id
                raise RuntimeError(
                    f"Pipeline run {resolved_run_id} already has active media crawl for sources {existing_sources}"
                )

            cfg.update(
                {
                    "sources": ordered_sources,
                    "bookmark_max_per_source": max_items,
                    "media_started": True,
                }
            )
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE pipeline_runs
                    SET status = 'running', config_json = ?, current_stage = 'crawl',
                        finished_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(cfg, ensure_ascii=False), now, resolved_run_id),
                )
        else:
            resolved_run_id = new_id("run_")
            cfg = {
                "sources": ordered_sources,
                "bookmark_max_per_source": max_items,
                "auto_resumed": False,
                "stage_a_done": True,
                "media_started": True,
            }
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO pipeline_runs(
                        id, kind, status, config_json, current_stage,
                        created_at, started_at, updated_at
                    ) VALUES (?, 'sync_and_compile', 'running', ?, 'crawl', ?, ?, ?)
                    """,
                    (resolved_run_id, json.dumps(cfg, ensure_ascii=False), now, now, now),
                )

        # Pre-seed listing/stage checkpoints for immediate progress visibility
        for src in ordered_sources:
            if src == "rss":
                for rss_row in self._list_enabled_rss_sources():
                    self._seed_checkpoint(
                        resolved_run_id,
                        "crawl",
                        "crawl_item",
                        f"rss_feed:{rss_row['id']}",
                        source_id="rss",
                        status="pending",
                        detail={"source_id": rss_row["id"], "title": rss_row["name"], "url": rss_row["url"]},
                    )
            else:
                self._seed_checkpoint(
                    resolved_run_id,
                    "crawl",
                    "crawl_list",
                    src,
                    source_id=src,
                    status="pending",
                    detail={"title": f"{src} 列表拉取"},
                )

        self._seed_checkpoint(
            resolved_run_id,
            "draft",
            "draft_focus",
            "focus",
            source_id="",
            status="pending",
            detail={"title": "当前关注草案"},
        )
        self._seed_checkpoint(
            resolved_run_id,
            "compile",
            "digest",
            "today",
            source_id="",
            status="pending",
            detail={"title": "每日推荐与提案收尾"},
        )

        # Only wait on Stage A if a personal import/Stage A task is actively running in this process.
        personal_task = self._personal_tasks.get(resolved_run_id)
        has_live_personal = personal_task is not None and not personal_task.done()
        self._ensure_stage_a_event(resolved_run_id, set_immediately=not has_live_personal)
        self._sync_run_counters(resolved_run_id, force_emit=True)

        loop = asyncio.get_running_loop()
        task = loop.create_task(self._run_media_and_compile(resolved_run_id, retry_failed=True))
        self._register_task(self._media_tasks, resolved_run_id, task)
        return resolved_run_id

    def recover_interrupted_runs(self) -> int:
        """Reset in-flight running checkpoints to pending and mark interrupted runs auto_resumed=True."""
        now = _utc_now_iso()
        with self.db.connect() as conn:
            running_rows = conn.execute(
                "SELECT id, config_json FROM pipeline_runs WHERE status = 'running'"
            ).fetchall()
            if not running_rows:
                return 0
            for row in running_rows:
                cfg = json.loads(str(row["config_json"] or "{}"))
                cfg["auto_resumed"] = True
                conn.execute(
                    "UPDATE pipeline_runs SET config_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(cfg, ensure_ascii=False), now, row["id"]),
                )
            conn.execute(
                """
                UPDATE pipeline_checkpoints
                SET status = 'pending', updated_at = ?
                WHERE status = 'running'
                  AND run_id IN (SELECT id FROM pipeline_runs WHERE status = 'running')
                """,
                (now,),
            )
        self.logger.log("INFO", "daemon.pipeline", f"recovered {len(running_rows)} interrupted pipeline run(s)")
        return len(running_rows)

    def schedule_startup_resume(self) -> asyncio.Task[list[str]]:
        """Schedule resume_unfinished_runs synchronously so wait_for_run tracks it immediately."""
        task = asyncio.get_running_loop().create_task(self.resume_unfinished_runs())
        self._active_resume_tasks.add(task)
        task.add_done_callback(self._active_resume_tasks.discard)
        return task

    async def resume_unfinished_runs(
        self,
        *,
        run_id: str | None = None,
        retry_failed: bool = True,
    ) -> list[str]:
        """Resume unfinished pipeline runs (re-running only non-done checkpoints)."""
        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._active_resume_tasks.add(cur_task)
        try:
            return await self._resume_unfinished_runs_impl(run_id=run_id, retry_failed=retry_failed)
        finally:
            if cur_task is not None:
                self._active_resume_tasks.discard(cur_task)

    @staticmethod
    def _has_work_for_run(
        cfg: dict[str, Any],
        cps: list[dict[str, Any]],
        *,
        retry_failed: bool,
    ) -> tuple[bool, bool]:
        allowed_statuses = ("pending", "running", "failed") if retry_failed else ("pending", "running")
        has_personal_work = any(
            c["stage"] in {"import_personal", "draft_me_core"} and c["status"] in allowed_statuses
            for c in cps
        )
        has_open_media_cp = any(
            c["stage"] in {"crawl_list", "crawl_item", "draft_focus", "rate", "classify_focus", "extract", "compile_topic", "digest"}
            and c["status"] in allowed_statuses
            for c in cps
        )
        has_digest_cp = any(c["stage"] == "digest" for c in cps)
        has_unseeded_media = bool(cfg.get("media_started")) and not has_digest_cp
        return has_personal_work, (has_open_media_cp or has_unseeded_media)

    async def _resume_unfinished_runs_impl(
        self,
        *,
        run_id: str | None = None,
        retry_failed: bool = True,
    ) -> list[str]:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            if run_id is not None:
                row = conn.execute("SELECT * FROM pipeline_runs WHERE id = ?", (run_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Unknown pipeline run: {run_id}")
                rows = [dict(row)]
            else:
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM pipeline_runs WHERE status = 'running' ORDER BY created_at ASC, rowid ASC"
                    ).fetchall()
                ]

        resumed_ids: list[str] = []
        tasks_to_await: list[asyncio.Task[None]] = []
        loop = asyncio.get_running_loop()

        for row in rows:
            rid = str(row["id"])
            if run_id is not None and row["status"] == "completed":
                continue

            cfg = json.loads(str(row["config_json"] or "{}"))
            with self.db.connect() as conn:
                cps = [dict(c) for c in conn.execute("SELECT * FROM pipeline_checkpoints WHERE run_id = ?", (rid,)).fetchall()]

            has_personal_work, has_media_work = self._has_work_for_run(cfg, cps, retry_failed=retry_failed)

            if not has_personal_work and not has_media_work:
                # Re-sync and finalize only if the run was still marked 'running'
                if row["status"] == "running":
                    self._finalize_run_status(rid)
                continue

            if row["status"] != "running":
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE pipeline_runs SET status = 'running', finished_at = NULL, updated_at = ? WHERE id = ?",
                        (now, rid),
                    )

            existing_p = self._personal_tasks.get(rid)
            has_live_personal = existing_p is not None and not existing_p.done()
            if has_live_personal:
                self._ensure_stage_a_event(rid, set_immediately=False)
            elif has_personal_work:
                self._ensure_stage_a_event(rid, reset_pending=True, set_immediately=False)
            else:
                self._ensure_stage_a_event(rid, set_immediately=True)

            launched_any = False
            if has_personal_work and not has_live_personal:
                p_task = loop.create_task(self._run_personal_and_stage_a(rid, retry_failed=retry_failed))
                self._register_task(self._personal_tasks, rid, p_task)
                tasks_to_await.append(p_task)
                launched_any = True

            if has_media_work:
                existing_m = self._media_tasks.get(rid)
                if existing_m is None or existing_m.done():
                    m_task = loop.create_task(self._run_media_and_compile(rid, retry_failed=retry_failed))
                    self._register_task(self._media_tasks, rid, m_task)
                    tasks_to_await.append(m_task)
                    launched_any = True

            if launched_any:
                resumed_ids.append(rid)

        if tasks_to_await:
            await asyncio.gather(*tasks_to_await)
        return resumed_ids

    async def wait_for_run(self, run_id: str | None = None) -> dict[str, Any]:
        """Await any active tasks associated with run_id and return latest status."""
        rid = run_id
        if rid is None:
            latest = self._get_latest_run_row()
            if latest is None:
                return self.get_status(None)
            rid = str(latest["id"])

        while True:
            cur_task = asyncio.current_task()
            pending_resumes = [
                t for t in list(self._active_resume_tasks)
                if not t.done() and t is not cur_task
            ]
            if pending_resumes:
                await asyncio.gather(*pending_resumes)
                continue
            pending: list[asyncio.Task[None]] = []
            for pool in (self._personal_tasks, self._media_tasks):
                task = pool.get(rid)
                if task is not None and not task.done():
                    pending.append(task)
            if not pending:
                break
            await asyncio.gather(*pending)
        return self.get_status(rid)

    async def shutdown(self) -> None:
        """Cancel and cleanly await all active pipeline tasks on daemon shutdown."""
        active: list[asyncio.Task[Any]] = []
        for task in list(self._active_resume_tasks):
            if not task.done():
                task.cancel()
                active.append(task)
        for pool in (self._personal_tasks, self._media_tasks):
            for task in list(pool.values()):
                if not task.done():
                    task.cancel()
                    active.append(task)
        for task in active:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._active_resume_tasks.clear()
        self._personal_tasks.clear()
        self._media_tasks.clear()

    async def _execute_import_personal_cp(
        self,
        run_id: str,
        item_key: str,
        detail: dict[str, Any],
        owner_names: list[str],
    ) -> None:
        abs_path = Path(str(detail.get("abs_path") or ""))
        source_type = str(detail.get("source_type") or "personal_note")
        default_author = owner_names[0] if owner_names else ""
        self._update_checkpoint(run_id, "import", "import_personal", item_key, source_id="personal", status="running", error_msg="")
        try:
            if abs_path.suffix.lower() in {".pdf", ".epub"}:
                res = await asyncio.to_thread(
                    import_uploaded_file,
                    self.coord,
                    abs_path,
                    filename=item_key,
                    author=default_author,
                    source_type="book",
                    is_self=True,
                )
            else:
                res = await asyncio.to_thread(
                    import_personal_file,
                    self.coord,
                    abs_path,
                    owner_names=owner_names,
                    source_type=source_type,
                )
            self._update_checkpoint(
                run_id,
                "import",
                "import_personal",
                item_key,
                source_id="personal",
                status="done",
                detail={"doc_id": res.doc_id, "deduplicated": res.deduplicated},
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "import",
                "import_personal",
                item_key,
                source_id="personal",
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id)

    async def _execute_draft_me_core_cp(self, run_id: str) -> None:
        last_done = 0
        last_total = 1
        last_phase = "正在准备个人表达语料"
        self._update_checkpoint(
            run_id,
            "draft",
            "draft_me_core",
            "me_core",
            source_id="personal",
            status="running",
            error_msg="",
            detail={
                "title": "方法论与世界观草案",
                "progress_done": last_done,
                "progress_total": last_total,
                "phase": last_phase,
            },
        )
        self._sync_run_counters(run_id, force_emit=True)

        def _on_progress(done_steps: int, total_steps: int, phase: str) -> None:
            nonlocal last_done, last_total, last_phase
            last_total = max(1, int(total_steps))
            last_done = min(last_total, max(0, int(done_steps)))
            last_phase = phase
            self._update_checkpoint(
                run_id,
                "draft",
                "draft_me_core",
                "me_core",
                source_id="personal",
                status="running",
                error_msg="",
                detail={
                    "title": "方法论与世界观草案",
                    "progress_done": last_done,
                    "progress_total": last_total,
                    "phase": last_phase,
                },
            )
            self._sync_run_counters(run_id, force_emit=True)

        try:
            with bind_llm_usage_context(run_id, "draft_me_core"):
                drafts = await synthesize_personal_core_drafts(
                    self.coord,
                    self.llm_router,
                    on_progress=_on_progress,
                )
            self._update_checkpoint(
                run_id,
                "draft",
                "draft_me_core",
                "me_core",
                source_id="personal",
                status="done",
                detail={
                    "title": "方法论与世界观草案",
                    "methodology": str(drafts["methodology"]),
                    "worldview": str(drafts["worldview"]),
                    "progress_done": last_total,
                    "progress_total": last_total,
                    "phase": "方法论与世界观草案已生成",
                },
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "draft",
                "draft_me_core",
                "me_core",
                source_id="personal",
                status="failed",
                error_msg=_safe_error(exc),
                detail={
                    "title": "方法论与世界观草案",
                    "progress_done": last_done,
                    "progress_total": last_total,
                    "phase": last_phase,
                },
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id, force_emit=True)

    async def _execute_rss_feed_cp(self, run_id: str, src_id: str, title: str) -> None:
        item_key = f"rss_feed:{src_id}"
        self._update_checkpoint(run_id, "crawl", "crawl_item", item_key, source_id="rss", status="running", error_msg="")
        try:
            list_res = await call_rss_list_all(self.rss_plugin, cursor=None, source_ids=[src_id])
            if list_res.outcome == SyncOutcome.UNAVAILABLE or (list_res.errors and not list_res.items):
                err = list_res.errors[0].get("error", list_res.outcome.value) if list_res.errors else list_res.outcome.value
                raise RuntimeError(str(err))
            stats = upsert_rss_entries(self.db, list_res.items)
            self._update_checkpoint(
                run_id,
                "crawl",
                "crawl_item",
                item_key,
                source_id="rss",
                status="done",
                detail={
                    "source_id": src_id,
                    "title": title,
                    "entries_indexed": len(list_res.items),
                    "inserted": stats["inserted"],
                    "updated": stats["updated"],
                },
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "crawl",
                "crawl_item",
                item_key,
                source_id="rss",
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id)

    async def _execute_bookmark_item_cp(
        self,
        run_id: str,
        platform: str,
        plugin: Any,
        item_key: str,
        item: ItemRef,
    ) -> str | None:
        origin_ref = item.url or item.external_id
        self._update_checkpoint(run_id, "crawl", "crawl_item", item_key, source_id=platform, status="running", error_msg="")
        try:
            with self.db.connect() as conn:
                already = conn.execute(
                    "SELECT doc_id FROM discoveries WHERE channel = ? AND origin_ref = ? LIMIT 1",
                    (platform, origin_ref),
                ).fetchone()
            if already is not None:
                doc_id = str(already["doc_id"])
                self._update_checkpoint(
                    run_id,
                    "crawl",
                    "crawl_item",
                    item_key,
                    source_id=platform,
                    status="done",
                    detail={"doc_id": doc_id, "skipped_fetch": True, "title": item.title},
                )
                return doc_id

            fetched = await plugin.fetch_item_content(item)
            if fetched.outcome in {
                SyncOutcome.CONTENT_FETCH_FAILED,
                SyncOutcome.AUTH_EXPIRED,
                SyncOutcome.UNAVAILABLE,
                SyncOutcome.RATE_LIMITED,
            }:
                raise RuntimeError(fetched.error or fetched.outcome.value)

            ingest_res = await localize_and_ingest_bookmark_item(self.coord, self.db, plugin, item, fetched)
            self._update_checkpoint(
                run_id,
                "crawl",
                "crawl_item",
                item_key,
                source_id=platform,
                status="done",
                detail={"doc_id": ingest_res.doc_id, "title": fetched.title or item.title},
            )
            return ingest_res.doc_id
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "crawl",
                "crawl_item",
                item_key,
                source_id=platform,
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
            return None
        finally:
            self._sync_run_counters(run_id)

    async def _execute_draft_focus_cp(self, run_id: str) -> None:
        self._update_checkpoint(run_id, "draft", "draft_focus", "focus", status="running", error_msg="")
        self._sync_run_counters(run_id, force_emit=True)
        try:
            with bind_llm_usage_context(run_id, "draft_focus"):
                focus_path = await synthesize_current_focus_draft(self.coord, self.llm_router)
            self._update_checkpoint(
                run_id,
                "draft",
                "draft_focus",
                "focus",
                status="done",
                detail={"focus_path": str(focus_path)},
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "draft",
                "draft_focus",
                "focus",
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id, force_emit=True)

    async def _execute_rate_cp(self, run_id: str, doc_id: str, source_id: str) -> None:
        self._update_checkpoint(run_id, "compile", "rate", doc_id, source_id=source_id, status="running", error_msg="")
        try:
            with bind_llm_usage_context(run_id, "rate"):
                res = await rate_document(self.coord, self.llm_router, doc_id)
            self._update_checkpoint(
                run_id,
                "compile",
                "rate",
                doc_id,
                source_id=source_id,
                status="done",
                detail={"doc_id": doc_id, "score": res.get("display_score")},
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "compile",
                "rate",
                doc_id,
                source_id=source_id,
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id)

    async def _execute_extract_cp(self, run_id: str, doc_id: str, source_id: str) -> None:
        self._update_checkpoint(run_id, "compile", "extract", doc_id, source_id=source_id, status="running", error_msg="")
        try:
            with bind_llm_usage_context(run_id, "extract"):
                ext = await extract_single_document(self.coord, self.llm_router, doc_id)
            self._update_checkpoint(
                run_id,
                "compile",
                "extract",
                doc_id,
                source_id=source_id,
                status="done",
                detail={
                    "doc_id": doc_id,
                    "topics": ext.get("topics") or [],
                    "affected_topics": ext.get("affected_topics") or [],
                    "reused": bool(ext.get("reused", False)),
                },
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "compile",
                "extract",
                doc_id,
                source_id=source_id,
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id)

    async def _execute_compile_topic_cp(
        self,
        run_id: str,
        slug: str,
        *,
        all_snaps: list[tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self._update_checkpoint(run_id, "compile", "compile_topic", slug, status="running", error_msg="")
        try:
            with bind_llm_usage_context(run_id, "compile_topic"):
                res = await compile_single_topic(self.coord, self.llm_router, slug, all_snaps=all_snaps)
            self._update_checkpoint(
                run_id,
                "compile",
                "compile_topic",
                slug,
                status="done",
                detail={"rel_path": res.get("rel_path"), "updated": bool(res.get("updated"))},
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "compile",
                "compile_topic",
                slug,
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )
        finally:
            self._sync_run_counters(run_id)

    async def _execute_digest_cp(self, run_id: str) -> None:
        self._update_checkpoint(run_id, "compile", "digest", "today", status="running", error_msg="")
        try:
            self.coord.rebuild_index_md()
            with bind_llm_usage_context(run_id, "digest"):
                recs = await build_today_recommendations(
                    self.coord,
                    self.llm_router,
                    timezone_name=self.timezone_name,
                )
                doc_ids = self._collect_crawled_doc_ids(run_id)
                props = await generate_proposals_for_documents(self.coord, self.llm_router, doc_ids)
            self._update_checkpoint(
                run_id,
                "compile",
                "digest",
                "today",
                status="done",
                detail={"recommendations": len(recs), "proposals": len(props)},
            )
        except Exception as exc:
            self._update_checkpoint(
                run_id,
                "compile",
                "digest",
                "today",
                status="failed",
                error_msg=_safe_error(exc),
                increment_retry=True,
            )

    async def _run_personal_and_stage_a(self, run_id: str, *, retry_failed: bool) -> None:
        stage_a_event = self._ensure_stage_a_event(run_id, set_immediately=False)
        try:
            row = self._get_run_row(run_id)
            cfg = json.loads(str(row["config_json"] or "{}"))
            owner_names = [str(n) for n in (cfg.get("owner_names") or []) if str(n).strip()]

            with self.db.connect() as conn:
                import_cps = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM pipeline_checkpoints WHERE run_id = ? AND stage = 'import_personal' ORDER BY item_key",
                        (run_id,),
                    ).fetchall()
                ]

            self._set_run_stage(run_id, "import_personal")
            sem = asyncio.Semaphore(self.max_concurrency)

            async def _import_one(cp: dict[str, Any]) -> None:
                status = str(cp["status"])
                if status in {"done", "skipped"} or (status == "failed" and not retry_failed):
                    return
                detail = json.loads(str(cp["detail_json"] or "{}"))
                async with sem:
                    await self._execute_import_personal_cp(run_id, str(cp["item_key"]), detail, owner_names)

            if import_cps:
                await asyncio.gather(*(_import_one(cp) for cp in import_cps))

            # Stage A: synthesize methodology + worldview from self blocks
            self._set_run_stage(run_id, "draft_me_core")
            core_cp = self._get_checkpoint(run_id, "draft_me_core", "me_core")
            if core_cp is None or (
                core_cp["status"] not in {"done", "skipped"}
                and (core_cp["status"] != "failed" or retry_failed)
            ):
                await self._execute_draft_me_core_cp(run_id)

            updated_cfg = self._update_run_config(run_id, stage_a_done=True)
            if not updated_cfg.get("media_started"):
                self._set_run_stage(run_id, "awaiting_media", status="awaiting_media")
            self._sync_run_counters(run_id, force_emit=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.log("ERROR", "daemon.pipeline", f"personal/stage_a failed: {_safe_error(exc)}", job_id=run_id)
            self._set_run_stage(run_id, "failed", status="failed", finished=True, error_msg=_safe_error(exc))
        finally:
            stage_a_event.set()

    def _list_enabled_rss_sources(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT id, name, url FROM sources WHERE plugin_id = 'rss' AND enabled = 1 ORDER BY id"
                ).fetchall()
            ]

    async def _crawl_rss_source(self, run_id: str, *, retry_failed: bool) -> None:
        rss_sources = self._list_enabled_rss_sources()
        if not rss_sources:
            list_res = await call_rss_list_all(self.rss_plugin, cursor=None, source_ids=None)
            stats = upsert_rss_entries(self.db, list_res.items) if list_res.items else {"inserted": 0, "updated": 0, "total": 0}
            self._update_checkpoint(
                run_id,
                "crawl",
                "crawl_list",
                "rss",
                source_id="rss",
                status="done",
                detail={"entries_indexed": len(list_res.items), "inserted": stats["inserted"], "updated": stats["updated"]},
            )
            self._sync_run_counters(run_id, force_emit=True)
            return

        for src in rss_sources:
            src_id = str(src["id"])
            item_key = f"rss_feed:{src_id}"
            title = str(src["name"] or src_id)
            cp = self._get_checkpoint(run_id, "crawl_item", item_key)
            if cp is None:
                self._seed_checkpoint(
                    run_id,
                    "crawl",
                    "crawl_item",
                    item_key,
                    source_id="rss",
                    status="pending",
                    detail={"source_id": src_id, "title": title, "url": str(src["url"] or "")},
                )
                cp = self._get_checkpoint(run_id, "crawl_item", item_key)
            if cp is not None and (cp["status"] in {"done", "skipped"} or (cp["status"] == "failed" and not retry_failed)):
                continue
            await self._execute_rss_feed_cp(run_id, src_id, title)

    async def _crawl_bookmark_source(
        self,
        run_id: str,
        platform: str,
        max_items: int,
        compile_queue: asyncio.Queue[str | None],
        queued_doc_ids: set[str],
        *,
        retry_failed: bool,
    ) -> None:
        plugin = self.registry.get_source(platform)
        if plugin is None:
            self._update_checkpoint(
                run_id,
                "crawl",
                "crawl_list",
                platform,
                source_id=platform,
                status="skipped",
                detail={"reason": "plugin not registered"},
            )
            return

        list_cp = self._get_checkpoint(run_id, "crawl_list", platform)
        list_detail: dict[str, Any] = json.loads(str(list_cp["detail_json"] or "{}")) if list_cp else {}

        if list_cp is None or (
            list_cp["status"] not in {"done", "skipped"}
            and (list_cp["status"] != "failed" or retry_failed)
        ):
            self._update_checkpoint(run_id, "crawl", "crawl_list", platform, source_id=platform, status="running")
            try:
                prev_cursor = read_source_cursor(self.db, platform)
                list_res = await plugin.list_new_items(prev_cursor)
                if list_res.outcome in {
                    SyncOutcome.AUTH_EXPIRED,
                    SyncOutcome.RATE_LIMITED,
                    SyncOutcome.DEPENDENCY_MISSING,
                    SyncOutcome.CONTENT_FETCH_FAILED,
                    SyncOutcome.UNAVAILABLE,
                }:
                    raw_err = list_res.errors[0].get("error", list_res.outcome.value) if list_res.errors else list_res.outcome.value
                    safe_err = _safe_error(str(raw_err))
                    _mark_source_health(self.db, platform, platform, plugin.display_name, "degraded", safe_err)
                    self._update_checkpoint(
                        run_id,
                        "crawl",
                        "crawl_list",
                        platform,
                        source_id=platform,
                        status="failed",
                        error_msg=safe_err,
                        increment_retry=True,
                    )
                    self._sync_run_counters(run_id, force_emit=True)
                    return

                if list_res.outcome == SyncOutcome.ZERO_NEW or not list_res.items:
                    _mark_source_health(self.db, platform, platform, plugin.display_name, "healthy", "")
                    list_detail = {
                        "count": 0,
                        "next_cursor": list_res.next_cursor or "",
                        "truncated": False,
                        "list_outcome": list_res.outcome.value,
                    }
                    self._update_checkpoint(
                        run_id,
                        "crawl",
                        "crawl_list",
                        platform,
                        source_id=platform,
                        status="done",
                        detail=list_detail,
                    )
                    self._sync_run_counters(run_id, force_emit=True)
                    return

                truncated = len(list_res.items) > max_items
                selected = list_res.items[:max_items]
                for item in selected:
                    self._seed_checkpoint(
                        run_id,
                        "crawl",
                        "crawl_item",
                        f"{platform}:{item.external_id}",
                        source_id=platform,
                        status="pending",
                        detail={"title": item.title, "item_ref": _serialize_item_ref(item)},
                    )
                list_detail = {
                    "count": len(selected),
                    "next_cursor": list_res.next_cursor or "",
                    "truncated": truncated,
                    "list_outcome": list_res.outcome.value,
                }
                self._update_checkpoint(
                    run_id,
                    "crawl",
                    "crawl_list",
                    platform,
                    source_id=platform,
                    status="done",
                    detail=list_detail,
                )
                self._sync_run_counters(run_id, force_emit=True)
            except Exception as exc:
                self._update_checkpoint(
                    run_id,
                    "crawl",
                    "crawl_list",
                    platform,
                    source_id=platform,
                    status="failed",
                    error_msg=_safe_error(exc),
                    increment_retry=True,
                )
                self._sync_run_counters(run_id, force_emit=True)
                return

        if list_cp is not None and list_cp["status"] == "failed" and not retry_failed:
            return

        with self.db.connect() as conn:
            item_cps = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM pipeline_checkpoints
                    WHERE run_id = ? AND stage = 'crawl_item' AND source_id = ?
                    ORDER BY item_key
                    """,
                    (run_id, platform),
                ).fetchall()
            ]

        for cp in item_cps:
            cp_status = str(cp["status"])
            item_key = str(cp["item_key"])
            detail = json.loads(str(cp["detail_json"] or "{}"))
            if cp_status in {"done", "skipped"}:
                existing_doc_id = str(detail.get("doc_id") or "")
                if existing_doc_id and existing_doc_id not in queued_doc_ids:
                    await self._maybe_enqueue_doc(run_id, existing_doc_id, platform, compile_queue, queued_doc_ids, retry_failed=retry_failed)
                continue
            if cp_status == "failed" and not retry_failed:
                continue

            raw_ref = detail.get("item_ref") or {}
            item = _deserialize_item_ref(raw_ref)
            doc_id = await self._execute_bookmark_item_cp(run_id, platform, plugin, item_key, item)
            if doc_id:
                await self._maybe_enqueue_doc(run_id, doc_id, platform, compile_queue, queued_doc_ids, retry_failed=retry_failed)

        # Commit source cursor ONLY when every item for this platform succeeded and list wasn't truncated
        self._try_commit_bookmark_source_cursor(run_id, platform, plugin)

    def _try_commit_bookmark_source_cursor(self, run_id: str, platform: str, plugin: Any) -> None:
        """Commit deferred next_cursor and restore source health once all items are done and untruncated."""
        list_cp = self._get_checkpoint(run_id, "crawl_list", platform)
        if list_cp is None or list_cp["status"] != "done":
            return
        list_detail: dict[str, Any] = json.loads(str(list_cp["detail_json"] or "{}"))
        with self.db.connect() as conn:
            statuses = [
                str(r["status"])
                for r in conn.execute(
                    "SELECT status FROM pipeline_checkpoints WHERE run_id = ? AND stage = 'crawl_item' AND source_id = ?",
                    (run_id, platform),
                ).fetchall()
            ]
        all_done = bool(statuses) and all(st in {"done", "skipped"} for st in statuses)
        if not statuses:
            return
        failed_cnt = sum(1 for st in statuses if st == "failed")
        next_cursor = str(list_detail.get("next_cursor") or "")
        truncated = bool(list_detail.get("truncated", False))
        list_outcome = str(list_detail.get("list_outcome") or SyncOutcome.SUCCESS.value)
        if all_done and not truncated and list_outcome != SyncOutcome.PARTIAL_SUCCESS.value and next_cursor:
            commit_bookmark_cursor(
                self.db,
                platform,
                platform,
                plugin.display_name,
                next_cursor,
                health_status="healthy",
                last_error="",
            )
            return

        if failed_cnt > 0:
            _mark_source_health(
                self.db,
                platform,
                platform,
                plugin.display_name,
                "degraded",
                f"{failed_cnt} items pending retry",
            )
            return

        reason = (
            "batch truncated at limit; cursor deferred"
            if truncated
            else ("partial listing; cursor deferred" if list_outcome == SyncOutcome.PARTIAL_SUCCESS.value else "")
        )
        _mark_source_health(
            self.db,
            platform,
            platform,
            plugin.display_name,
            "healthy",
            reason,
        )

    async def _maybe_enqueue_doc(
        self,
        run_id: str,
        doc_id: str,
        source_id: str,
        compile_queue: asyncio.Queue[str | None],
        queued_doc_ids: set[str],
        *,
        retry_failed: bool,
    ) -> None:
        if not doc_id or doc_id in queued_doc_ids:
            return
        with self.db.connect() as conn:
            doc_row = conn.execute("SELECT id, title, is_self FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc_row is None or int(doc_row["is_self"]) == 1:
            return

        title = str(doc_row["title"] or doc_id)
        self._seed_checkpoint(run_id, "compile", "rate", doc_id, source_id=source_id, status="pending", detail={"title": title, "doc_id": doc_id})

        rate_cp = self._get_checkpoint(run_id, "rate", doc_id)
        allowed = {"pending", "running", "failed"} if retry_failed else {"pending", "running"}
        needs_work = rate_cp is not None and rate_cp["status"] in allowed
        self._sync_run_counters(run_id)
        if needs_work:
            queued_doc_ids.add(doc_id)
            await compile_queue.put(doc_id)

    async def _process_single_doc_compile(
        self,
        run_id: str,
        doc_id: str,
        *,
        retry_failed: bool,
    ) -> None:
        rate_cp = self._get_checkpoint(run_id, "rate", doc_id)
        source_id = str(rate_cp["source_id"]) if rate_cp else ""
        if rate_cp is not None and (
            rate_cp["status"] in {"pending", "running"} or (rate_cp["status"] == "failed" and retry_failed)
        ):
            await self._execute_rate_cp(run_id, doc_id, source_id)

    async def _execute_classify_focus_batch(
        self,
        run_id: str,
        batch_doc_ids: list[str],
    ) -> None:
        if not batch_doc_ids:
            return
        for did in batch_doc_ids:
            cp = self._get_checkpoint(run_id, "classify_focus", did)
            src_id = str(cp["source_id"]) if cp else ""
            self._update_checkpoint(run_id, "compile", "classify_focus", did, source_id=src_id, status="running", error_msg="")
        self._sync_run_counters(run_id)
        try:
            with bind_llm_usage_context(run_id, "classify_focus"):
                res = await classify_documents_for_focus_items(
                    self.coord,
                    self.llm_router,
                    doc_ids=batch_doc_ids,
                    batch_size=len(batch_doc_ids),
                    max_concurrency=1,
                )
            tagged = int(res.get("tagged_relations") or 0)
            for did in batch_doc_ids:
                cp = self._get_checkpoint(run_id, "classify_focus", did)
                src_id = str(cp["source_id"]) if cp else ""
                self._update_checkpoint(
                    run_id,
                    "compile",
                    "classify_focus",
                    did,
                    source_id=src_id,
                    status="done",
                    detail={"doc_id": did, "tagged_relations": tagged},
                )
        except Exception as exc:
            err_text = _safe_error(exc)
            for did in batch_doc_ids:
                cp = self._get_checkpoint(run_id, "classify_focus", did)
                src_id = str(cp["source_id"]) if cp else ""
                self._update_checkpoint(
                    run_id,
                    "compile",
                    "classify_focus",
                    did,
                    source_id=src_id,
                    status="failed",
                    error_msg=err_text,
                    increment_retry=True,
                )
        finally:
            self._sync_run_counters(run_id)

    async def _run_media_and_compile(self, run_id: str, *, retry_failed: bool) -> None:
        try:
            row = self._get_run_row(run_id)
            cfg = json.loads(str(row["config_json"] or "{}"))
            ordered_sources = _order_sources(list(cfg.get("sources") or []))
            max_items = max(1, int(cfg.get("bookmark_max_per_source") or 50))
            stage_a_event = self._ensure_stage_a_event(run_id, set_immediately=False)
            crawl_done_event = asyncio.Event()
            compile_queue: asyncio.Queue[str | None] = asyncio.Queue()
            queued_doc_ids: set[str] = set()
            sem = asyncio.Semaphore(self.max_concurrency)

            # Seed pre-existing done crawl items or pending compile checkpoints (resume support)
            with self.db.connect() as conn:
                pre_crawled = conn.execute(
                    """
                    SELECT source_id, detail_json FROM pipeline_checkpoints
                    WHERE run_id = ? AND stage = 'crawl_item' AND status = 'done'
                    """,
                    (run_id,),
                ).fetchall()
                pre_compile = conn.execute(
                    """
                    SELECT item_key, source_id FROM pipeline_checkpoints
                    WHERE run_id = ? AND stage IN ('rate', 'extract') AND status != 'done'
                    """,
                    (run_id,),
                ).fetchall()
            for r in pre_crawled:
                d = json.loads(str(r["detail_json"] or "{}"))
                did = str(d.get("doc_id") or "")
                if did:
                    await self._maybe_enqueue_doc(run_id, did, str(r["source_id"] or ""), compile_queue, queued_doc_ids, retry_failed=retry_failed)
            for r in pre_compile:
                await self._maybe_enqueue_doc(run_id, str(r["item_key"]), str(r["source_id"] or ""), compile_queue, queued_doc_ids, retry_failed=retry_failed)

            worker_count = max(1, self.max_concurrency)

            async def _crawl_lane() -> None:
                self._set_run_stage(run_id, "crawl")
                try:
                    async with self.crawl_lock:
                        for src in ordered_sources:
                            if src == "rss":
                                await self._crawl_rss_source(run_id, retry_failed=retry_failed)
                            else:
                                await self._crawl_bookmark_source(
                                    run_id,
                                    src,
                                    max_items,
                                    compile_queue,
                                    queued_doc_ids,
                                    retry_failed=retry_failed,
                                )
                finally:
                    crawl_done_event.set()
                    for _ in range(worker_count):
                        await compile_queue.put(None)

            async def _compile_worker() -> None:
                while True:
                    doc_id = await compile_queue.get()
                    try:
                        if doc_id is None:
                            return
                        async with sem:
                            await self._process_single_doc_compile(run_id, doc_id, retry_failed=retry_failed)
                    finally:
                        compile_queue.task_done()

            async def _stage_b_task() -> None:
                await crawl_done_event.wait()
                await stage_a_event.wait()
                self._set_run_stage(run_id, "draft_focus")
                focus_cp = self._get_checkpoint(run_id, "draft_focus", "focus")
                if focus_cp is not None and (
                    focus_cp["status"] in {"done", "skipped"} or (focus_cp["status"] == "failed" and not retry_failed)
                ):
                    return
                await self._execute_draft_focus_cp(run_id)

            crawl_task = asyncio.create_task(_crawl_lane())
            worker_tasks = [asyncio.create_task(_compile_worker()) for _ in range(worker_count)]
            focus_task = asyncio.create_task(_stage_b_task())
            try:
                await asyncio.gather(crawl_task, *worker_tasks)
                await focus_task

                # Classify all crawled external documents against current focus items (M:N tags)
                self._set_run_stage(run_id, "compile")
                crawled_doc_ids = self._collect_crawled_doc_ids(run_id)
                if crawled_doc_ids:
                    with self.db.connect() as conn:
                        focus_count = int(conn.execute("SELECT COUNT(*) FROM focus_items").fetchone()[0])
                        doc_meta = {
                            str(r["id"]): str(r["title"] or r["id"])
                            for r in conn.execute(
                                f"SELECT id, title FROM documents WHERE id IN ({','.join('?' for _ in crawled_doc_ids)})",
                                tuple(crawled_doc_ids),
                            ).fetchall()
                        }
                        src_map = {}
                        for r in conn.execute(
                            "SELECT source_id, detail_json FROM pipeline_checkpoints WHERE run_id = ? AND stage = 'crawl_item' AND status = 'done'",
                            (run_id,),
                        ).fetchall():
                            d_json = json.loads(str(r["detail_json"] or "{}"))
                            if d_json.get("doc_id"):
                                src_map[str(d_json["doc_id"])] = str(r["source_id"] or "")

                    for did in crawled_doc_ids:
                        self._seed_checkpoint(
                            run_id,
                            "compile",
                            "classify_focus",
                            did,
                            source_id=src_map.get(did, ""),
                            status="pending" if focus_count > 0 else "skipped",
                            detail={"title": doc_meta.get(did, did), "doc_id": did},
                        )
                    self._sync_run_counters(run_id, force_emit=True)

                    if focus_count > 0:
                        allowed_cf = {"pending", "running", "failed"} if retry_failed else {"pending", "running"}
                        pending_cf_docs = [
                            did
                            for did in crawled_doc_ids
                            if (cp := self._get_checkpoint(run_id, "classify_focus", did)) is not None
                            and cp["status"] in allowed_cf
                        ]
                        batches = [pending_cf_docs[i : i + 20] for i in range(0, len(pending_cf_docs), 20)]

                        async def _run_cf_batch(b: list[str]) -> None:
                            async with sem:
                                await self._execute_classify_focus_batch(run_id, b)

                        await asyncio.gather(*(_run_cf_batch(b) for b in batches))
            except BaseException:
                for t in (crawl_task, focus_task, *worker_tasks):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(crawl_task, focus_task, *worker_tasks, return_exceptions=True)
                raise

            # Serial final digest: rebuild index, build recommendations, generate proposals
            self._set_run_stage(run_id, "digest")
            digest_cp = self._get_checkpoint(run_id, "digest", "today")
            if digest_cp is None or (
                digest_cp["status"] not in {"done", "skipped"}
                and (digest_cp["status"] != "failed" or retry_failed)
            ):
                await self._execute_digest_cp(run_id)

            self._finalize_run_status(run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.log("ERROR", "daemon.pipeline", f"media pipeline failed: {_safe_error(exc)}", job_id=run_id)
            self._set_run_stage(run_id, "failed", status="failed", finished=True, error_msg=_safe_error(exc))
            self._sync_run_counters(run_id, force_emit=True)

    def _collect_crawled_doc_ids(self, run_id: str) -> list[str]:
        doc_ids: list[str] = []
        seen: set[str] = set()
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT detail_json FROM pipeline_checkpoints
                WHERE run_id = ? AND stage = 'crawl_item' AND status = 'done' AND source_id != 'rss'
                ORDER BY item_key
                """,
                (run_id,),
            ).fetchall()
            for r in rows:
                d = json.loads(str(r["detail_json"] or "{}"))
                did = str(d.get("doc_id") or "")
                if did and did not in seen:
                    doc_row = conn.execute("SELECT is_self FROM documents WHERE id = ?", (did,)).fetchone()
                    if doc_row is not None and int(doc_row["is_self"]) == 0:
                        seen.add(did)
                        doc_ids.append(did)
        return doc_ids

    def _collect_affected_topics(self, run_id: str, *, doc_ids: list[str] | None = None) -> list[str]:
        if doc_ids is not None and not doc_ids:
            return []
        topics: list[str] = []
        seen: set[str] = set()
        with self.db.connect() as conn:
            if doc_ids is None:
                rows = conn.execute(
                    """
                    SELECT item_key, detail_json FROM pipeline_checkpoints
                    WHERE run_id = ? AND stage = 'extract' AND status = 'done'
                    ORDER BY item_key
                    """,
                    (run_id,),
                ).fetchall()
            else:
                placeholders = ",".join("?" for _ in doc_ids)
                rows = conn.execute(
                    f"""
                    SELECT item_key, detail_json FROM pipeline_checkpoints
                    WHERE run_id = ? AND stage = 'extract' AND status = 'done'
                      AND item_key IN ({placeholders})
                    ORDER BY item_key
                    """,
                    (run_id, *doc_ids),
                ).fetchall()
            for r in rows:
                detail = json.loads(str(r["detail_json"] or "{}"))
                if "affected_topics" in detail and isinstance(detail["affected_topics"], list):
                    raw_topics = detail["affected_topics"]
                elif "topics" in detail and isinstance(detail["topics"], list):
                    raw_topics = detail["topics"]
                else:
                    raw_topics = []
                    snap_row = conn.execute(
                        "SELECT extracted_json FROM extraction_snapshots WHERE doc_id = ? ORDER BY id DESC LIMIT 1",
                        (r["item_key"],),
                    ).fetchone()
                    if snap_row is not None:
                        snap = json.loads(str(snap_row["extracted_json"] or "{}"))
                        raw_topics = snap.get("topics") or []
                for t in raw_topics:
                    slug = _safe_topic_slug(str(t))
                    if slug and slug not in seen:
                        seen.add(slug)
                        topics.append(slug)
        return sorted(topics)

    def _finalize_run_status(self, run_id: str) -> None:
        with self.db.connect() as conn:
            failed_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM pipeline_checkpoints WHERE run_id = ? AND status = 'failed'",
                    (run_id,),
                ).fetchone()[0]
            )
        final_status = "completed_with_errors" if failed_cnt > 0 else "completed"
        self._set_run_stage(run_id, final_status, status=final_status, finished=True)
        self._sync_run_counters(run_id, force_emit=True)

    async def retry_checkpoint(self, run_id: str, stage: str, item_key: str) -> dict[str, Any]:
        """Retry a single checkpoint item without re-running unrelated checkpoints."""
        row = self._get_run_row(run_id)
        cp = self._get_checkpoint(run_id, stage, item_key)
        if cp is None:
            raise KeyError(f"Unknown checkpoint: {run_id}/{stage}/{item_key}")

        cfg = json.loads(str(row["config_json"] or "{}"))
        detail = json.loads(str(cp["detail_json"] or "{}"))
        lane = str(cp["lane"])
        source_id = str(cp["source_id"] or "")

        processed_doc_ids: list[str] = []

        if stage == "import_personal":
            owner_names = [str(n) for n in (cfg.get("owner_names") or []) if str(n).strip()]
            await self._execute_import_personal_cp(run_id, item_key, detail, owner_names)
        elif stage == "draft_me_core":
            await self._execute_draft_me_core_cp(run_id)
        elif stage == "crawl_list":
            q: asyncio.Queue[str | None] = asyncio.Queue()
            seen_docs: set[str] = set()
            async with self.crawl_lock:
                if item_key == "rss":
                    await self._crawl_rss_source(run_id, retry_failed=True)
                else:
                    await self._crawl_bookmark_source(
                        run_id,
                        item_key,
                        int(cfg.get("bookmark_max_per_source") or 50),
                        q,
                        seen_docs,
                        retry_failed=True,
                    )
            while not q.empty():
                did = q.get_nowait()
                if did:
                    await self._process_single_doc_compile(run_id, did, retry_failed=True)
                    processed_doc_ids.append(did)
        elif stage == "crawl_item":
            if source_id == "rss" and item_key.startswith("rss_feed:"):
                rss_src_id = item_key.split(":", 1)[1]
                async with self.crawl_lock:
                    await self._execute_rss_feed_cp(run_id, rss_src_id, str(detail.get("title") or rss_src_id))
            else:
                plugin = self.registry.get_source(source_id)
                if plugin is None:
                    self._update_checkpoint(
                        run_id,
                        lane,
                        stage,
                        item_key,
                        source_id=source_id,
                        status="failed",
                        error_msg=f"Source plugin not registered: {source_id}",
                        increment_retry=True,
                    )
                else:
                    item = _deserialize_item_ref(detail.get("item_ref") or {})
                    async with self.crawl_lock:
                        doc_id = await self._execute_bookmark_item_cp(run_id, source_id, plugin, item_key, item)
                        self._try_commit_bookmark_source_cursor(run_id, source_id, plugin)
                    if doc_id:
                        q_single: asyncio.Queue[str | None] = asyncio.Queue()
                        await self._maybe_enqueue_doc(run_id, doc_id, source_id, q_single, set(), retry_failed=True)
                        while not q_single.empty():
                            did = q_single.get_nowait()
                            if did:
                                await self._process_single_doc_compile(run_id, did, retry_failed=True)
                                processed_doc_ids.append(did)
        elif stage == "draft_focus":
            await self._execute_draft_focus_cp(run_id)
        elif stage == "rate":
            await self._execute_rate_cp(run_id, item_key, source_id)
        elif stage == "classify_focus":
            await self._execute_classify_focus_batch(run_id, [item_key])
        elif stage == "extract":
            await self._execute_extract_cp(run_id, item_key, source_id)
            processed_doc_ids.append(item_key)
        elif stage == "compile_topic":
            await self._execute_compile_topic_cp(run_id, item_key)
            self.coord.rebuild_index_md()
        elif stage == "digest":
            await self._execute_digest_cp(run_id)
        else:
            raise ValueError(f"Unsupported checkpoint stage: {stage}")

        if processed_doc_ids:
            with self.db.connect() as conn:
                has_focus = int(conn.execute("SELECT COUNT(*) FROM focus_items").fetchone()[0]) > 0
                doc_titles = {
                    str(r["id"]): str(r["title"] or r["id"])
                    for r in conn.execute(
                        f"SELECT id, title FROM documents WHERE id IN ({','.join('?' for _ in processed_doc_ids)})",
                        tuple(processed_doc_ids),
                    ).fetchall()
                }
            if has_focus:
                for did in processed_doc_ids:
                    self._seed_checkpoint(
                        run_id,
                        "compile",
                        "classify_focus",
                        did,
                        source_id=source_id,
                        status="pending",
                        detail={"title": doc_titles.get(did, did), "doc_id": did},
                    )
                await self._execute_classify_focus_batch(run_id, processed_doc_ids)
                self.coord.rebuild_index_md()

            affected_topics = self._collect_affected_topics(run_id, doc_ids=processed_doc_ids)
            if affected_topics:
                for slug in affected_topics:
                    self._seed_checkpoint(
                        run_id,
                        "compile",
                        "compile_topic",
                        slug,
                        status="pending",
                        detail={"title": f"专题 {slug}", "topic_slug": slug},
                    )
                self._sync_run_counters(run_id, force_emit=True)
                for slug in affected_topics:
                    await self._execute_compile_topic_cp(run_id, slug)
                self.coord.rebuild_index_md()

        # Refresh overall run status if it was in a terminal-with-errors state
        current_run = self._get_run_row(run_id)
        if current_run["status"] in {"completed_with_errors", "failed"}:
            with self.db.connect() as conn:
                still_open = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM pipeline_checkpoints WHERE run_id = ? AND status IN ('failed', 'pending', 'running')",
                        (run_id,),
                    ).fetchone()[0]
                )
            if still_open == 0:
                self._set_run_stage(run_id, "completed", status="completed", finished=True)
            else:
                self._set_run_stage(run_id, "completed_with_errors", status="completed_with_errors", finished=True)

        status_payload = self._sync_run_counters(run_id, force_emit=True)
        updated_cp = self._get_checkpoint(run_id, stage, item_key)
        return {"checkpoint": updated_cp, "run": status_payload}

    def get_status(self, run_id: str | None = None) -> dict[str, Any]:
        """Return rich dual-lane progress status, stage breakdown, per-source bars, and checkpoints."""
        if run_id is not None:
            run_row = self._get_run_row(run_id)
        else:
            run_row = self._get_latest_run_row()

        if run_row is None:
            return {
                "run_id": None,
                "kind": "",
                "status": "idle",
                "auto_resumed": False,
                "current_stage": "",
                "error_msg": "",
                "stages": [],
                "crawl": {
                    "done": 0,
                    "total": 0,
                    "failed": 0,
                    "percent": 0.0,
                    "rss_headlines_indexed": 0,
                    "discovering": [],
                    "by_source": {},
                },
                "compile": {
                    "done": 0,
                    "total": 0,
                    "failed": 0,
                    "percent": 0.0,
                    "running": False,
                    "me_core_done": 0,
                    "me_core_total": 0,
                    "me_core_failed": 0,
                    "me_core_running": False,
                    "me_core_phase": "",
                    "focus_done": 0,
                    "focus_total": 0,
                    "focus_failed": 0,
                    "focus_running": False,
                    "rated_done": 0,
                    "rated_total": 0,
                    "rated_failed": 0,
                    "classified_done": 0,
                    "classified_total": 0,
                    "classified_failed": 0,
                    "extracted_done": 0,
                    "extracted_total": 0,
                    "extracted_failed": 0,
                    "topics_done": 0,
                    "topics_total": 0,
                    "topics_failed": 0,
                    "llm": self._query_llm_telemetry(None),
                },
                "checkpoints": [],
                "failed_items": [],
                "created_at": None,
                "started_at": None,
                "finished_at": None,
                "updated_at": None,
            }

        rid = str(run_row["id"])
        cfg = json.loads(str(run_row["config_json"] or "{}"))
        with self.db.connect() as conn:
            cps = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM pipeline_checkpoints WHERE run_id = ? ORDER BY updated_at DESC, stage, item_key",
                    (rid,),
                ).fetchall()
            ]

        def _count_group(items: list[dict[str, Any]]) -> tuple[int, int, int]:
            total = len(items)
            done = sum(1 for c in items if c["status"] in {"done", "skipped"})
            failed = sum(1 for c in items if c["status"] == "failed")
            return done, total, failed

        def _stage_status(items: list[dict[str, Any]], *, fallback_done: bool = False) -> str:
            if not items:
                return "done" if fallback_done else "pending"
            statuses = {c["status"] for c in items}
            if "running" in statuses:
                return "running"
            if "pending" in statuses:
                return "running" if ("done" in statuses or "failed" in statuses) else "pending"
            if "failed" in statuses:
                return "failed"
            return "done"

        import_cps = [c for c in cps if c["stage"] == "import_personal"]
        core_cps = [c for c in cps if c["stage"] == "draft_me_core"]
        crawl_list_cps = [c for c in cps if c["stage"] == "crawl_list"]
        crawl_item_cps = [c for c in cps if c["stage"] == "crawl_item"]
        focus_cps = [c for c in cps if c["stage"] == "draft_focus"]
        rate_cps = [c for c in cps if c["stage"] == "rate"]
        classify_cps = [c for c in cps if c["stage"] == "classify_focus"]
        extract_cps = [c for c in cps if c["stage"] == "extract"]
        topic_cps = [c for c in cps if c["stage"] == "compile_topic"]
        compile_lane_cps = [c for c in cps if c["lane"] == "compile"]

        c_done, c_total, c_failed = _count_group(crawl_item_cps)
        discovering = [str(c["item_key"]) for c in crawl_list_cps if c["status"] in {"pending", "running"}]
        rss_headlines_indexed = 0
        for cp in cps:
            if cp["source_id"] == "rss" and cp["stage"] in {"crawl_item", "crawl_list"}:
                detail = json.loads(str(cp["detail_json"] or "{}"))
                rss_headlines_indexed += int(detail.get("entries_indexed") or 0)

        crawl_finished_empty = (
            c_total == 0
            and bool(cfg.get("media_started"))
            and (
                (bool(crawl_list_cps) and all(c["status"] in {"done", "skipped"} for c in crawl_list_cps))
                or (not crawl_list_cps and run_row["status"] in {"completed", "completed_with_errors"})
            )
        )
        crawl_pct = round(c_done * 100.0 / c_total, 1) if c_total > 0 else (100.0 if crawl_finished_empty else 0.0)

        # Build per-source crawl summary
        configured_sources = [str(s) for s in (cfg.get("sources") or [])]
        source_keys = list(dict.fromkeys([*configured_sources, *[str(c["source_id"]) for c in crawl_item_cps if c["source_id"]]]))
        by_source: dict[str, dict[str, Any]] = {}
        for src_id in source_keys:
            src_items = [c for c in crawl_item_cps if c["source_id"] == src_id]
            src_lists = [c for c in crawl_list_cps if c["source_id"] == src_id or c["item_key"] == src_id]
            s_done, s_total, s_failed = _count_group(src_items)
            is_disc = any(c["status"] in {"pending", "running"} for c in src_lists)
            list_failed = any(c["status"] == "failed" for c in src_lists)
            if is_disc:
                s_status = "discovering"
            elif list_failed and s_total == 0:
                s_status = "failed"
            elif s_total == 0 and src_lists and all(c["status"] in {"done", "skipped"} for c in src_lists):
                s_status = "done"
            else:
                s_status = _stage_status(src_items)
            by_source[src_id] = {
                "done": s_done,
                "failed": s_failed,
                "total": s_total,
                "status": s_status,
                "discovering": is_disc,
            }

        wiki_done, wiki_total, wiki_failed = _count_group(compile_lane_cps)
        wiki_running = any(c["status"] == "running" for c in compile_lane_cps)
        rated_done, rated_total, rated_failed = _count_group(rate_cps)
        cls_done, cls_total, cls_failed = _count_group(classify_cps)
        ext_done, ext_total, ext_failed = _count_group(extract_cps)
        top_done, top_total, top_failed = _count_group(topic_cps)

        imp_done, imp_total, imp_failed = _count_group(import_cps)
        me_core_done, me_core_total, me_core_failed, me_core_running, me_core_phase = self._summarize_draft_core_progress(core_cps)
        foc_done, foc_total, foc_failed = _count_group(focus_cps)
        foc_running = any(c["status"] == "running" for c in focus_cps)

        comp_done = wiki_done + me_core_done + foc_done
        comp_total = wiki_total + me_core_total + foc_total
        comp_failed = wiki_failed + me_core_failed + foc_failed
        comp_running = wiki_running or me_core_running or foc_running
        comp_finished_empty = comp_total == 0 and run_row["status"] in {"completed", "completed_with_errors"}
        comp_pct = round(comp_done * 100.0 / comp_total, 1) if comp_total > 0 else (100.0 if comp_finished_empty else 0.0)
        wiki_finished_empty = wiki_total == 0 and run_row["status"] in {"completed", "completed_with_errors"}

        stages = [
            {
                "stage": "import_personal",
                "label": "个人导入",
                "mode": "parallel",
                "status": _stage_status(import_cps, fallback_done=bool(cfg.get("stage_a_done"))),
                "done": imp_done,
                "total": imp_total,
                "failed": imp_failed,
            },
            {
                "stage": "draft_me_core",
                "label": "方法论/世界观",
                "mode": "parallel",
                "status": _stage_status(core_cps, fallback_done=bool(cfg.get("stage_a_done"))),
                "done": me_core_done,
                "total": me_core_total,
                "failed": me_core_failed,
                "phase": me_core_phase,
            },
            {
                "stage": "crawl",
                "label": "媒体抓取",
                "mode": "serial",
                "status": _stage_status(crawl_item_cps + crawl_list_cps, fallback_done=crawl_finished_empty),
                "done": c_done,
                "total": c_total,
                "failed": c_failed,
            },
            {
                "stage": "draft_focus",
                "label": "当前关注",
                "mode": "parallel",
                "status": _stage_status(focus_cps),
                "done": foc_done,
                "total": foc_total,
                "failed": foc_failed,
            },
            {
                "stage": "compile",
                "label": "Wiki 编译",
                "mode": "parallel",
                "status": _stage_status(compile_lane_cps, fallback_done=wiki_finished_empty),
                "done": wiki_done,
                "total": wiki_total,
                "failed": wiki_failed,
            },
        ]

        # Sort checkpoints with failed first, then running/pending, then done/skipped
        priority = {"failed": 0, "running": 1, "pending": 2, "done": 3, "skipped": 4}
        formatted_cps: list[dict[str, Any]] = []
        for cp in sorted(cps, key=lambda c: (priority.get(str(c["status"]), 9), str(c["stage"]), str(c["item_key"]))):
            detail = json.loads(str(cp["detail_json"] or "{}"))
            formatted_cps.append(
                {
                    "lane": cp["lane"],
                    "stage": cp["stage"],
                    "item_key": cp["item_key"],
                    "source_id": cp["source_id"],
                    "status": cp["status"],
                    "title": str(detail.get("title") or cp["item_key"]),
                    "doc_id": detail.get("doc_id"),
                    "error_msg": cp["error_msg"],
                    "retry_count": int(cp["retry_count"] or 0),
                    "updated_at": cp["updated_at"],
                }
            )
        failed_items = [cp for cp in formatted_cps if cp["status"] == "failed"]

        return {
            "run_id": rid,
            "kind": run_row["kind"],
            "status": run_row["status"],
            "auto_resumed": bool(cfg.get("auto_resumed", False)),
            "current_stage": run_row["current_stage"],
            "error_msg": run_row["error_msg"],
            "stages": stages,
            "crawl": {
                "done": c_done,
                "total": c_total,
                "failed": c_failed,
                "percent": crawl_pct,
                "rss_headlines_indexed": rss_headlines_indexed,
                "discovering": discovering,
                "by_source": by_source,
            },
            "compile": {
                "done": comp_done,
                "total": comp_total,
                "failed": comp_failed,
                "percent": comp_pct,
                "running": comp_running,
                "me_core_done": me_core_done,
                "me_core_total": me_core_total,
                "me_core_failed": me_core_failed,
                "me_core_running": me_core_running,
                "me_core_phase": me_core_phase,
                "focus_done": foc_done,
                "focus_total": foc_total,
                "focus_failed": foc_failed,
                "focus_running": foc_running,
                "rated_done": rated_done,
                "rated_total": rated_total,
                "rated_failed": rated_failed,
                "classified_done": cls_done,
                "classified_total": cls_total,
                "classified_failed": cls_failed,
                "extracted_done": ext_done,
                "extracted_total": ext_total,
                "extracted_failed": ext_failed,
                "topics_done": top_done,
                "topics_total": top_total,
                "topics_failed": top_failed,
                "llm": self._query_llm_telemetry(rid),
            },
            "checkpoints": formatted_cps,
            "failed_items": failed_items,
            "created_at": run_row["created_at"],
            "started_at": run_row["started_at"],
            "finished_at": run_row["finished_at"],
            "updated_at": run_row["updated_at"],
        }
