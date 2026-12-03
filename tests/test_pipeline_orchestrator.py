from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.daemon.jobs import JobEventBus
from doraku.daemon.pipeline import PipelineOrchestrator
from doraku.ingest.dedup import ingest_document
from doraku.ingest.personal import scan_personal_directory
from doraku.ingest.plugins.base import (
    FetchedContent,
    HealthReport,
    ItemRef,
    ListResult,
    SyncOutcome,
)
from doraku.ingest.plugins.rss import RssSourcePlugin, import_opml
from doraku.llm.cold_start import CurrentFocusOutput, PersonalCoreOutput, SelfMapExtract
from doraku.llm.focus_classifier import DocFocusMatch, FocusBatchClassifyOutput
from doraku.llm.proposals import ProposalCheckOutput
from doraku.llm.rating import RatingOutput
from doraku.llm.recommend import RecommendItemSignal, RecommendRankOutput
from doraku.llm.wiki_compiler import DocumentExtractOutput, TopicCompileOutput
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file
from doraku.storage.profile_cards import ProfileCard, save_profile_cards


def _make_env(tmp_path: Path) -> tuple[DorakuConfig, Database, StorageCoordinator, StructuredLogger, JobEventBus, PluginRegistry, RssSourcePlugin]:
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(cfg.logs_dir, mirror_stdout=False)
    bus = JobEventBus()
    registry = PluginRegistry(db)
    rss_plugin = RssSourcePlugin(db, logger)
    registry.register_source(rss_plugin, initial_status="ready", default_enabled=True)
    return cfg, db, coord, logger, bus, registry, rss_plugin


def test_scan_personal_directory_recursive_and_blocks_symlink_escape(tmp_path: Path):
    root = tmp_path / "personal"
    (root / "caifang").mkdir(parents=True)
    (root / "speech" / "waic2026").mkdir(parents=True)
    (root / "think").mkdir(parents=True)
    (root / "books").mkdir(parents=True)
    (root / ".git").mkdir(parents=True)
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "__pycache__").mkdir(parents=True)

    iv_file = root / "caifang" / "20260101-iv.md"
    iv_file.write_text("张涛：你好。\n\n方汉：从终局倒推。\n", encoding="utf-8")
    talk_file = root / "speech" / "waic2026" / "talk.markdown"
    talk_file.write_text("# 演讲正文\n\n第一性原理。\n", encoding="utf-8")
    note_file = root / "think" / "note.txt"
    note_file.write_text("个人思考笔记。\n", encoding="utf-8")
    book_file = root / "books" / "guide.pdf"
    book_file.write_bytes(b"%PDF-1.4\n%fake\n")

    # Ignored files and directories
    (root / ".git" / "ignored.md").write_text("ignored", encoding="utf-8")
    (root / ".hidden.md").write_text("ignored hidden", encoding="utf-8")
    (root / "node_modules" / "pkg" / "readme.md").write_text("ignored", encoding="utf-8")
    (root / "__pycache__" / "cache.md").write_text("ignored", encoding="utf-8")
    (root / "think" / "sub.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")

    # Symlink escapes (both file symlink and directory symlink)
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("SECRET OUTSIDE FILE", encoding="utf-8")
    (root / "escape_link.md").symlink_to(outside_file)

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "secret.md").write_text("SECRET DIR FILE", encoding="utf-8")
    (root / "escape_dir").symlink_to(outside_dir)

    before_mtimes = {p: p.stat().st_mtime_ns for p in (iv_file, talk_file, note_file, book_file)}

    scanned = scan_personal_directory(root)
    by_rel = {item["rel_path"]: item for item in scanned}
    assert set(by_rel.keys()) == {
        "books/guide.pdf",
        "caifang/20260101-iv.md",
        "speech/waic2026/talk.markdown",
        "think/note.txt",
    }
    assert by_rel["caifang/20260101-iv.md"]["source_type"] == "personal_interview"
    assert by_rel["speech/waic2026/talk.markdown"]["source_type"] == "personal_speech"
    assert by_rel["think/note.txt"]["source_type"] == "personal_note"
    assert by_rel["books/guide.pdf"]["source_type"] == "book"
    assert by_rel["caifang/20260101-iv.md"]["abs_path"] == str(iv_file.resolve())
    assert by_rel["caifang/20260101-iv.md"]["size_bytes"] == iv_file.stat().st_size

    # Strictly read-only: source files untouched
    for path_obj, old_mtime in before_mtimes.items():
        assert path_obj.stat().st_mtime_ns == old_mtime

    with pytest.raises((FileNotFoundError, NotADirectoryError, ValueError)):
        scan_personal_directory(tmp_path / "does-not-exist")


class _StubSocialPlugin:
    stage = "M2"

    def __init__(
        self,
        plugin_id: str,
        items: list[ItemRef],
        tracker: dict[str, Any],
        *,
        delay: float = 0.04,
        next_cursor: str = "cur_done",
    ) -> None:
        self.plugin_id = plugin_id
        self.display_name = plugin_id.title()
        self._items = items
        self._tracker = tracker
        self._delay = delay
        self._next_cursor = next_cursor

    async def check_health(self) -> HealthReport:
        return HealthReport(plugin_id=self.plugin_id, status="ready")

    async def list_new_items(self, cursor: str | None) -> ListResult:
        self._tracker["list_calls"].append((self.plugin_id, cursor))
        return ListResult(outcome=SyncOutcome.SUCCESS, items=list(self._items), next_cursor=self._next_cursor)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        self._tracker["crawl_in_flight"] += 1
        self._tracker["crawl_max_in_flight"] = max(
            self._tracker["crawl_max_in_flight"],
            self._tracker["crawl_in_flight"],
        )
        self._tracker["fetched_ids"].append(item.external_id)
        try:
            await asyncio.sleep(self._delay)
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=f"# {item.title}\n\n来自 {self.plugin_id} 的深度实践总结 {item.external_id}。\n",
                canonical_url=item.url,
                author=item.author or "Author",
                published_at=item.published_at,
                metadata=dict(item.metadata),
            )
        finally:
            self._tracker["crawl_in_flight"] -= 1
            self._tracker["crawl_last_finished_at"] = time.monotonic()


@pytest.mark.asyncio
async def test_pipeline_serial_crawl_parallel_compile_and_two_stage_drafts(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)

    personal_dir = tmp_path / "personal"
    (personal_dir / "caifang").mkdir(parents=True)
    (personal_dir / "think").mkdir(parents=True)
    (personal_dir / "caifang" / "20260101-访谈.md").write_text(
        "张涛：主持人问题不应进入观点。\n\n方汉：从终局倒推产品与研发优先级。\n",
        encoding="utf-8",
    )
    (personal_dir / "think" / "思考笔记.md").write_text(
        "开源推理引擎的单位成本决定了应用层护城河。\n",
        encoding="utf-8",
    )

    tracker: dict[str, Any] = {
        "crawl_in_flight": 0,
        "crawl_max_in_flight": 0,
        "crawl_last_finished_at": 0.0,
        "list_calls": [],
        "fetched_ids": [],
    }
    zh_items = [
        ItemRef(external_id=f"zh:{i}", title=f"知乎文章 {i}", url=f"https://zhuanlan.zhihu.com/p/{i}", source_id="zhihu")
        for i in range(1, 4)
    ]
    wb_items = [
        ItemRef(external_id=f"wb:{i}", title=f"微博动态 {i}", url=f"https://weibo.com/1/{i}", source_id="weibo")
        for i in range(1, 4)
    ]
    registry.register_source(_StubSocialPlugin("zhihu", zh_items, tracker, delay=0.04, next_cursor="zh_c3"), initial_status="ready", default_enabled=True)
    registry.register_source(_StubSocialPlugin("weibo", wb_items, tracker, delay=0.04, next_cursor="wb_c3"), initial_status="ready", default_enabled=True)

    llm_stats: dict[str, Any] = {
        "compile_in_flight": 0,
        "compile_max_in_flight": 0,
        "compile_first_started_at": None,
        "stage_a_finished_at": None,
        "stage_b_started_at": None,
        "rated_doc_ids": [],
        "extracted_doc_ids": [],
    }

    class _TrackingRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                # Find any valid [[doc_id@v1#pXX]] anchor in prompt
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return SelfMapExtract(
                    methods=[f"从终局倒推研发 {cite}".strip()],
                    worldview_points=[f"推理成本决定壁垒 {cite}".strip()],
                    focus_topics=["AI工程"],
                )
            if schema is PersonalCoreOutput:
                with db.connect() as conn:
                    row = conn.execute(
                        "SELECT d.id, b.block_id FROM documents d JOIN doc_blocks b ON b.doc_id=d.id "
                        "WHERE d.is_self=1 AND b.speaker_role='self' LIMIT 1"
                    ).fetchone()
                cite = f"[[{row['id']}@v1#{row['block_id']}]]"
                llm_stats["stage_a_finished_at"] = time.monotonic()
                return PersonalCoreOutput(
                    methodology_md=f"# 我的方法论\n\n- 从终局倒推 {cite}\n",
                    worldview_md=f"# 我的世界观\n\n- 推理成本降维 {cite}\n",
                )
            if schema is CurrentFocusOutput:
                llm_stats["stage_b_started_at"] = time.monotonic()
                return CurrentFocusOutput(
                    focus_long_term=["AI 工程化"],
                    focus_current=["Agent Memory", "本地知识库"],
                    focus_occasional=["开源推理"],
                    focus_paused=[],
                )
            if schema in (RatingOutput, FocusBatchClassifyOutput, DocumentExtractOutput, TopicCompileOutput):
                if llm_stats["compile_first_started_at"] is None:
                    llm_stats["compile_first_started_at"] = time.monotonic()
                llm_stats["compile_in_flight"] += 1
                llm_stats["compile_max_in_flight"] = max(
                    llm_stats["compile_max_in_flight"],
                    llm_stats["compile_in_flight"],
                )
                try:
                    await asyncio.sleep(0.06)
                    if schema is RatingOutput:
                        with db.connect() as conn:
                            # Identify doc by title present in prompt
                            rows = conn.execute("SELECT id, title FROM documents").fetchall()
                        for r in rows:
                            if r["title"] in prompt:
                                llm_stats["rated_doc_ids"].append(r["id"])
                        return RatingOutput(score=4, reason="高质量实践")
                    if schema is FocusBatchClassifyOutput:
                        with db.connect() as conn:
                            focus_ids = [str(r["id"]) for r in conn.execute("SELECT id FROM focus_items").fetchall()]
                            doc_ids_all = [str(r["id"]) for r in conn.execute("SELECT id FROM documents WHERE is_self = 0").fetchall()]
                        matches = []
                        for did in doc_ids_all:
                            if did in prompt:
                                llm_stats["extracted_doc_ids"].append(did)
                                matches.append(DocFocusMatch(doc_id=did, focus_ids=focus_ids[:1], reason="相关"))
                        return FocusBatchClassifyOutput(matches=matches)
                    if schema is DocumentExtractOutput:
                        import re
                        m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                        assert m is not None
                        did, bid = m.group(1), m.group(2)
                        llm_stats["extracted_doc_ids"].append(did)
                        return DocumentExtractOutput(
                            topics=["ai_infra"],
                            key_facts=[f"事实摘要 [[{did}@v1#{bid}]]"],
                            summary="实践总结",
                        )
                    import re
                    m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                    cite = f"[[{m.group(1)}]]" if m else ""
                    return TopicCompileOutput(title="AI Infra", body_md=f"# AI Infra\n\n- 核心观察 {cite}\n")
                finally:
                    llm_stats["compile_in_flight"] -= 1
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            if schema is ProposalCheckOutput:
                return ProposalCheckOutput(material_change=False)
            raise AssertionError(f"Unexpected schema: {schema}")

    orch = PipelineOrchestrator(
        db,
        coord,
        logger,
        bus,
        registry,
        rss_plugin,
        _TrackingRouter(),
        crawl_lock=asyncio.Lock(),
        max_concurrency=4,
    )

    # Step 1: Personal import + Stage A
    run_id = orch.start_personal_import(personal_dir, owner_names=["方汉"])
    st1 = await orch.wait_for_run(run_id)
    assert st1["status"] == "awaiting_media"
    assert (coord.vault_dir / "wiki" / "me" / "methodology.md").exists()
    assert (coord.vault_dir / "wiki" / "me" / "worldview.md").exists()
    assert not (coord.vault_dir / "wiki" / "me" / "focus.md").exists()

    # Step 3: Media pipeline attaches to the SAME run_id
    media_run_id = orch.start_media_pipeline(sources=["zhihu", "weibo"])
    assert media_run_id == run_id
    # Calling start_media_pipeline again while running returns idempotently
    assert orch.start_media_pipeline(sources=["zhihu", "weibo"]) == run_id

    st2 = await orch.wait_for_run(run_id)
    assert st2["status"] == "completed"
    assert tracker["crawl_max_in_flight"] == 1
    assert llm_stats["compile_max_in_flight"] >= 2
    assert llm_stats["compile_first_started_at"] is not None
    assert llm_stats["compile_first_started_at"] < tracker["crawl_last_finished_at"]
    assert llm_stats["stage_b_started_at"] is not None
    assert llm_stats["stage_b_started_at"] >= tracker["crawl_last_finished_at"]
    assert llm_stats["stage_b_started_at"] >= llm_stats["stage_a_finished_at"]
    assert (coord.vault_dir / "wiki" / "me" / "focus.md").exists()

    # Verify source_cursors committed after all items done
    with db.connect() as conn:
        cursors = {r["source_id"]: r["cursor_value"] for r in conn.execute("SELECT source_id, cursor_value FROM source_cursors").fetchall()}
        self_ids = {r["id"] for r in conn.execute("SELECT id FROM documents WHERE is_self = 1").fetchall()}
        rated_self = conn.execute("SELECT COUNT(*) FROM ratings r JOIN documents d ON d.id=r.doc_id WHERE d.is_self = 1").fetchone()[0]
        tagged_self = conn.execute("SELECT COUNT(*) FROM document_focus_tags t JOIN documents d ON d.id=t.doc_id WHERE d.is_self = 1").fetchone()[0]
        tagged_ext = conn.execute("SELECT COUNT(*) FROM document_focus_tags t JOIN documents d ON d.id=t.doc_id WHERE d.is_self = 0").fetchone()[0]
    assert cursors.get("zhihu") == "zh_c3"
    assert cursors.get("weibo") == "wb_c3"
    assert len(self_ids) == 2
    assert rated_self == 0 and tagged_self == 0
    assert tagged_ext >= 6
    assert not (self_ids & set(llm_stats["extracted_doc_ids"]))

    assert st2["crawl"]["done"] == 6
    assert st2["crawl"]["total"] == 6
    assert st2["crawl"]["failed"] == 0
    assert st2["crawl"]["percent"] == 100.0
    assert st2["compile"]["total"] > 0
    assert st2["compile"]["done"] == st2["compile"]["total"]
    assert st2["compile"]["rated_done"] == 6
    assert st2["compile"]["classified_done"] == 6
    assert st2["crawl"]["by_source"]["zhihu"]["done"] == 3
    assert st2["crawl"]["by_source"]["weibo"]["done"] == 3


@pytest.mark.asyncio
async def test_pipeline_stage_b_waits_for_slow_stage_a_barrier(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    personal_dir = tmp_path / "personal"
    (personal_dir / "think").mkdir(parents=True)
    (personal_dir / "think" / "core.md").write_text("个人底层方法论原则。\n", encoding="utf-8")

    tracker: dict[str, Any] = {
        "crawl_in_flight": 0,
        "crawl_max_in_flight": 0,
        "crawl_last_finished_at": 0.0,
        "list_calls": [],
        "fetched_ids": [],
    }
    registry.register_source(
        _StubSocialPlugin(
            "zhihu",
            [ItemRef(external_id="zh:fast", title="快抓文章", url="https://zhuanlan.zhihu.com/p/fast", source_id="zhihu")],
            tracker,
            delay=0.01,
            next_cursor="zh_fast",
        ),
        initial_status="ready",
        default_enabled=True,
    )

    events_ts: dict[str, float] = {}

    class _SlowStageARouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                return SelfMapExtract(methods=["方法A"], worldview_points=["视角B"], focus_topics=["AI"])
            if schema is PersonalCoreOutput:
                await asyncio.sleep(0.15)
                with db.connect() as conn:
                    row = conn.execute("SELECT id FROM documents WHERE is_self = 1 LIMIT 1").fetchone()
                cite = f"[[{row['id']}@v1#p01]]"
                res = PersonalCoreOutput(
                    methodology_md=f"# 方法\n\n- 原则 {cite}\n",
                    worldview_md=f"# 世界观\n\n- 视角 {cite}\n",
                )
                events_ts["stage_a_done"] = time.monotonic()
                return res
            if schema is CurrentFocusOutput:
                events_ts["stage_b_start"] = time.monotonic()
                return CurrentFocusOutput(focus_current=["快抓话题"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"要点 {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(
        db,
        coord,
        logger,
        bus,
        registry,
        rss_plugin,
        _SlowStageARouter(),
        crawl_lock=asyncio.Lock(),
    )

    run_id = orch.start_personal_import(personal_dir, owner_names=["方汉"])
    # Immediately trigger Step 3 while Stage A is still sleeping!
    media_run_id = orch.start_media_pipeline(sources=["zhihu"])
    assert media_run_id == run_id

    st = await orch.wait_for_run(run_id)
    assert st["status"] == "completed"
    assert tracker["crawl_last_finished_at"] < events_ts["stage_a_done"]
    assert events_ts["stage_b_start"] >= events_ts["stage_a_done"]


@pytest.mark.asyncio
async def test_pipeline_auto_resume_after_crash_skips_completed_checkpoints(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)

    # Pre-ingest item 1 (already crawled + rated + extracted before simulated crash)
    doc1 = ingest_document(
        coord,
        title="Item 1 已完成",
        body="已完成文档正文。",
        source_type="zhihu",
        channel="zhihu",
        origin_ref="https://zhuanlan.zhihu.com/p/1",
        canonical_url="https://zhuanlan.zhihu.com/p/1",
    )
    now = datetime.now(timezone.utc).isoformat()
    item1_ref = {"external_id": "zh:1", "title": "Item 1 已完成", "url": "https://zhuanlan.zhihu.com/p/1", "source_id": "zhihu"}
    item2_ref = {"external_id": "zh:2", "title": "Item 2 待续传", "url": "https://zhuanlan.zhihu.com/p/2", "source_id": "zhihu"}
    item3_ref = {"external_id": "zh:3", "title": "Item 3 失败重试", "url": "https://zhuanlan.zhihu.com/p/3", "source_id": "zhihu"}

    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, updated_at)
            VALUES ('run_crash', 'sync_and_compile', 'running', ?, 'crawl', ?, ?, ?)
            """,
            (
                json.dumps({"sources": ["zhihu"], "bookmark_max_per_source": 50, "auto_resumed": False, "media_started": True, "stage_a_done": True}),
                now,
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO extraction_snapshots(doc_id, doc_hash, prompt_ver, model, extracted_json, created_at)
            VALUES (?, 'h1', 'v1', 'batch', ?, ?)
            """,
            (
                doc1.doc_id,
                json.dumps({"doc_id": doc1.doc_id, "version": 1, "topics": ["ai"], "compiled_topics": [], "key_facts": [f"已有事实 [[{doc1.doc_id}@v1#p01]]"], "summary": "ok"}),
                now,
            ),
        )
        cps = [
            ("run_crash", "crawl", "crawl_list", "zhihu", "zhihu", "done", json.dumps({"next_cursor": "zh_cur_3", "truncated": False, "list_outcome": "success"}), "", 0, now),
            ("run_crash", "crawl", "crawl_item", "zhihu:zh:1", "zhihu", "done", json.dumps({"doc_id": doc1.doc_id, "title": "Item 1 已完成", "item_ref": item1_ref}), "", 0, now),
            ("run_crash", "compile", "rate", doc1.doc_id, "zhihu", "done", "{}", "", 0, now),
            ("run_crash", "compile", "extract", doc1.doc_id, "zhihu", "done", json.dumps({"topics": ["ai"], "affected_topics": ["ai"]}), "", 0, now),
            ("run_crash", "crawl", "crawl_item", "zhihu:zh:2", "zhihu", "pending", json.dumps({"title": "Item 2 待续传", "item_ref": item2_ref}), "", 0, now),
            ("run_crash", "crawl", "crawl_item", "zhihu:zh:3", "zhihu", "failed", json.dumps({"title": "Item 3 失败重试", "item_ref": item3_ref}), "transient timeout", 1, now),
        ]
        conn.executemany(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            cps,
        )

    tracker: dict[str, Any] = {"crawl_in_flight": 0, "crawl_max_in_flight": 0, "crawl_last_finished_at": 0.0, "list_calls": [], "fetched_ids": []}
    registry.register_source(
        _StubSocialPlugin("zhihu", [ItemRef(**item1_ref), ItemRef(**item2_ref), ItemRef(**item3_ref)], tracker, delay=0.01, next_cursor="should_not_use"),
        initial_status="ready",
        default_enabled=True,
    )

    llm_called_docs: list[str] = []

    class _ResumeRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                if doc1.doc_id in prompt or "Item 1 已完成" in prompt:
                    raise AssertionError("Item 1 must NOT be re-rated on resume!")
                llm_called_docs.append("rate")
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                assert m is not None
                did = m.group(1)
                assert did != doc1.doc_id, "Item 1 must NOT be re-extracted on resume!"
                llm_called_docs.append(did)
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"事实 [[{did}@v1#{m.group(2)}]]"], summary="ok")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _ResumeRouter(), crawl_lock=asyncio.Lock())
    recovered = orch.recover_interrupted_runs()
    assert recovered == 1
    resumed_ids = await orch.resume_unfinished_runs()
    assert resumed_ids == ["run_crash"]

    assert tracker["list_calls"] == []
    assert tracker["fetched_ids"] == ["zh:2", "zh:3"]
    assert doc1.doc_id not in llm_called_docs

    st = orch.get_status("run_crash")
    assert st["status"] == "completed"
    assert st["auto_resumed"] is True
    assert st["crawl"]["done"] == 3
    assert st["crawl"]["failed"] == 0
    with db.connect() as conn:
        cur = conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone()
    assert cur is not None and cur["cursor_value"] == "zh_cur_3"


@pytest.mark.asyncio
async def test_rss_crawl_indexes_all_headlines_without_ingesting_into_documents(tmp_path: Path):
    cfg, db, coord, logger, bus, registry, _ = _make_env(tmp_path)

    opml_xml = """<?xml version="1.0"?><opml version="2.0"><body>
      <outline text="Feed A" xmlUrl="https://feed-a.example/rss"/>
      <outline text="Feed B" xmlUrl="https://feed-b.example/rss"/>
    </body></opml>"""
    import_opml(db, opml_xml)

    old_date = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    recent_date = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")

    def _build_feed_xml(name: str, count: int, pub_str: str) -> str:
        items_xml = "\n".join(
            f"<item><title>{name} Article {i}</title><guid>{name}-{i}</guid>"
            f"<link>https://{name}.example/p/{i}</link><pubDate>{pub_str}</pubDate>"
            f"<description>Summary for {name} {i}</description></item>"
            for i in range(1, count + 1)
        )
        return f"<?xml version='1.0'?><rss version='2.0'><channel><title>{name}</title>{items_xml}</channel></rss>"

    feed_a_xml = _build_feed_xml("feeda", 15, old_date)
    feed_b_xml = _build_feed_xml("feedb", 10, recent_date)

    def _handler(req: httpx.Request) -> httpx.Response:
        if "feed-a.example" in str(req.url):
            return httpx.Response(200, text=feed_a_xml)
        if "feed-b.example" in str(req.url):
            return httpx.Response(200, text=feed_b_xml)
        raise AssertionError(f"Article body URL must NEVER be fetched during RSS index: {req.url}")

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        rss_plugin = RssSourcePlugin(db, logger, client=client)

        async def _forbid_fetch(item: ItemRef) -> FetchedContent:
            raise AssertionError("fetch_item_content must NEVER be called for RSS!")

        rss_plugin.fetch_item_content = _forbid_fetch  # type: ignore[method-assign]
        registry.register_source(rss_plugin, initial_status="ready", default_enabled=True)

        class _NoopRouter:
            async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
                if schema is CurrentFocusOutput:
                    return CurrentFocusOutput(focus_current=["RSS 关注"])
                raise AssertionError(f"Unexpected LLM call for RSS-only run: {schema}")

        orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _NoopRouter(), crawl_lock=asyncio.Lock())
        run_id = orch.start_media_pipeline(sources=["rss"])
        st = await orch.wait_for_run(run_id)
        assert st["status"] == "completed"
        assert st["crawl"]["done"] == 2
        assert st["crawl"]["total"] == 2
        assert st["crawl"]["rss_headlines_indexed"] == 25

        with db.connect() as conn:
            rss_count = conn.execute("SELECT COUNT(*) FROM rss_entries").fetchone()[0]
            doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        assert rss_count == 25
        assert doc_count == 0
        assert list((cfg.vault_dir / "raw" / "rss").rglob("*")) == []

    # Part B: Verify JobRunner handle_daily_rss also indexes headlines ONLY
    app = create_app(cfg, llm_router=_NoopRouter(), enable_scheduler_loop=False, acquire_lock=False)
    async with httpx.AsyncClient(transport=transport) as client2:
        async with app.router.lifespan_context(app):
            c = app.state.container
            c.rss_plugin._client = client2
            c.rss_plugin.fetch_item_content = _forbid_fetch  # type: ignore[method-assign]
            job_id = c.runner.enqueue("daily_rss", {})
            await c.runner.run_until_idle()
            job = c.runner.get_job(job_id)
            assert job is not None and job["status"] == "succeeded"
            with c.db.connect() as conn:
                rss_count_2 = conn.execute("SELECT COUNT(*) FROM rss_entries").fetchone()[0]
                doc_count_2 = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            assert rss_count_2 == 25
            assert doc_count_2 == 0
            assert list((cfg.vault_dir / "raw" / "rss").rglob("*")) == []


@pytest.mark.asyncio
async def test_crawl_lock_prevents_concurrent_job_runner_and_pipeline_crawl(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])

    class _MinRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"Fact {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    app = create_app(cfg, llm_router=_MinRouter(), enable_scheduler_loop=False, acquire_lock=False)
    shared_tracker: dict[str, Any] = {
        "crawl_in_flight": 0,
        "crawl_max_in_flight": 0,
        "crawl_last_finished_at": 0.0,
        "list_calls": [],
        "fetched_ids": [],
    }

    async with app.router.lifespan_context(app):
        c = app.state.container
        zh = _StubSocialPlugin(
            "zhihu",
            [ItemRef(external_id="zh:lock1", title="Z1", url="https://zhuanlan.zhihu.com/p/lock1", source_id="zhihu")],
            shared_tracker,
            delay=0.06,
            next_cursor="z_lock",
        )
        hn = _StubSocialPlugin(
            "hackernews",
            [ItemRef(external_id="hn:lock1", title="H1", url="https://example.com/hn_lock1", source_id="hackernews")],
            shared_tracker,
            delay=0.06,
            next_cursor="h_lock",
        )
        c.registry.register_source(zh, initial_status="ready", default_enabled=True)
        c.registry.register_source(hn, initial_status="ready", default_enabled=True)

        c.runner.enqueue("sync_source", {"source_id": "hackernews"})
        runner_task = asyncio.create_task(c.runner.run_until_idle())
        run_id = c.pipeline.start_media_pipeline(sources=["zhihu"])
        await asyncio.gather(runner_task, c.pipeline.wait_for_run(run_id))

        assert shared_tracker["crawl_max_in_flight"] == 1
        assert "zh:lock1" in shared_tracker["fetched_ids"]
        assert "hn:lock1" in shared_tracker["fetched_ids"]


@pytest.mark.asyncio
async def test_pipeline_failure_isolation_redacts_errors_and_retries_single_checkpoint(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    items = [
        ItemRef(external_id="zh:ok", title="正常文章", url="https://zhuanlan.zhihu.com/p/ok", source_id="zhihu"),
        ItemRef(external_id="zh:bad", title="故障文章", url="https://zhuanlan.zhihu.com/p/bad", source_id="zhihu"),
    ]
    should_fail = {"zh:bad": True}
    fetch_calls: list[str] = []

    class _FlakyZhihu:
        plugin_id = "zhihu"
        display_name = "Zhihu"
        stage = "M2"

        async def check_health(self) -> HealthReport:
            return HealthReport(plugin_id="zhihu", status="ready")

        async def list_new_items(self, cursor: str | None) -> ListResult:
            return ListResult(outcome=SyncOutcome.SUCCESS, items=list(items), next_cursor="zh_cur_2")

        async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
            fetch_calls.append(item.external_id)
            if should_fail.get(item.external_id):
                return FetchedContent(
                    outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                    error="HTTP 429 Authorization: Bearer sk-secret-token-999 cookie=SESS_SECRET",
                )
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=f"# {item.title}\n\n正文内容 {item.external_id}。\n",
                canonical_url=item.url,
            )

    registry.register_source(_FlakyZhihu(), initial_status="ready", default_enabled=True)

    class _Router:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"Fact {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _Router(), crawl_lock=asyncio.Lock())
    run_id = orch.start_media_pipeline(sources=["zhihu"], bookmark_max_per_source=1)
    # Wait for truncated test first? Let's test failure isolation with max=50
    await orch.wait_for_run(run_id)
    with db.connect() as conn:
        # Cursor deferred due to bookmark_max_per_source=1 truncation
        assert conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone() is None

    run_id2 = orch.start_media_pipeline(sources=["zhihu"], bookmark_max_per_source=50)
    st = await orch.wait_for_run(run_id2)
    assert st["status"] == "completed_with_errors"
    assert st["crawl"]["done"] == 1
    assert st["crawl"]["failed"] == 1
    assert len(st["failed_items"]) == 1
    err_msg = st["failed_items"][0]["error_msg"]
    assert "sk-secret-token-999" not in err_msg
    assert "SESS_SECRET" not in err_msg
    assert st["failed_items"][0]["retry_count"] == 1
    with db.connect() as conn:
        assert conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone() is None

    # Retry only the failed item -> deferred source_cursors must commit and source health restore to healthy
    should_fail["zh:bad"] = False
    fetch_calls.clear()
    retried = await orch.retry_checkpoint(run_id2, "crawl_item", "zhihu:zh:bad")
    assert fetch_calls == ["zh:bad"]
    assert retried["checkpoint"]["status"] == "done"
    assert retried["run"]["status"] == "completed"
    assert retried["run"]["crawl"]["done"] == 2
    assert retried["run"]["crawl"]["failed"] == 0
    with db.connect() as conn:
        cur = conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone()
        src_row = conn.execute("SELECT health_status, last_error FROM sources WHERE id = 'zhihu'").fetchone()
    assert cur is not None and cur["cursor_value"] == "zh_cur_2"
    assert src_row is not None and src_row["health_status"] == "healthy" and src_row["last_error"] == ""


@pytest.mark.asyncio
async def test_lifespan_auto_resumes_pipeline_and_sync_source_rss_is_headline_only(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    db = Database(cfg.db_path)
    db.init_schema()
    import_opml(
        db,
        '<?xml version="1.0"?><opml version="2.0"><body><outline text="F1" xmlUrl="https://f1.ex/rss"/></body></opml>',
    )

    now = datetime.now(timezone.utc).isoformat()
    item_ref = {"external_id": "zh:boot", "title": "Boot Item", "url": "https://zhuanlan.zhihu.com/p/boot", "source_id": "zhihu"}
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, updated_at)
            VALUES ('run_boot', 'sync_and_compile', 'running', ?, 'crawl', ?, ?, ?)
            """,
            (json.dumps({"sources": ["zhihu"], "auto_resumed": False, "media_started": True, "stage_a_done": True}), now, now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_boot', 'crawl', 'crawl_list', 'zhihu', 'zhihu', 'done', '{"next_cursor":"c1","truncated":false,"list_outcome":"success"}', '', 0, ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_boot', 'crawl', 'crawl_item', 'zhihu:zh:boot', 'zhihu', 'running', ?, '', 0, ?)
            """,
            (json.dumps({"title": "Boot Item", "item_ref": item_ref}), now),
        )

    class _BootRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"Fact {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    app = create_app(cfg, llm_router=_BootRouter(), enable_scheduler_loop=False, acquire_lock=False)
    tracker = {"crawl_in_flight": 0, "crawl_max_in_flight": 0, "crawl_last_finished_at": 0.0, "list_calls": [], "fetched_ids": []}
    # Register stub zhihu plugin before lifespan starts? Inside lifespan it registers real ones, so test sync_source("rss") + lifespan task cleanly!
    feed_xml = "<rss version='2.0'><channel><title>F1</title><item><title>R1</title><guid>r1</guid><link>https://f1.ex/1</link></item></channel></rss>"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=feed_xml))) as client:
        async with app.router.lifespan_context(app):
            c = app.state.container
            # Wait briefly for auto-resumed startup task (even if real zhihu fails auth_required, it must finish as auto_resumed=True!)
            st = await c.pipeline.wait_for_run("run_boot")
            assert st["auto_resumed"] is True
            assert st["status"] in {"completed", "completed_with_errors"}

            # Also verify handle_sync_source("rss") indexes headlines ONLY
            c.rss_plugin._client = client
            async def _forbid_fetch(item: ItemRef) -> FetchedContent:
                raise AssertionError("fetch_item_content must NEVER be called on sync_source('rss')")
            c.rss_plugin.fetch_item_content = _forbid_fetch  # type: ignore[method-assign]
            job_id = c.runner.enqueue("sync_source", {"source_id": "rss"})
            await c.runner.run_until_idle()
            job = c.runner.get_job(job_id)
            assert job is not None and job["status"] == "succeeded"
            assert job["result"]["ingested"] == 0
            with c.db.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM rss_entries").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM documents WHERE source_type = 'rss'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_start_media_pipeline_after_failed_stage_a_restart_does_not_deadlock(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, updated_at)
            VALUES ('run_failed_stage_a', 'onboarding', 'awaiting_media', ?, 'awaiting_media', ?, ?, ?)
            """,
            (json.dumps({"sources": [], "media_started": False, "stage_a_done": True}), now, now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_failed_stage_a', 'draft', 'draft_me_core', 'me_core', 'personal', 'failed', '{}', 'LLM timeout', 1, ?)
            """,
            (now,),
        )

    tracker = {"crawl_in_flight": 0, "crawl_max_in_flight": 0, "crawl_last_finished_at": 0.0, "list_calls": [], "fetched_ids": []}
    registry.register_source(
        _StubSocialPlugin(
            "zhihu",
            [ItemRef(external_id="zh:rec1", title="Rec 1", url="https://zhuanlan.zhihu.com/p/rec1", source_id="zhihu")],
            tracker,
            delay=0.01,
            next_cursor="zh_rec1",
        ),
        initial_status="ready",
        default_enabled=True,
    )

    class _Router:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"Fact {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    # Fresh orchestrator after restart (empty _personal_tasks and _stage_a_events)
    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _Router(), crawl_lock=asyncio.Lock())
    rid = orch.start_media_pipeline(sources=["zhihu"])
    assert rid == "run_failed_stage_a"
    st = await asyncio.wait_for(orch.wait_for_run(rid), timeout=3.0)
    assert st["status"] == "completed_with_errors"  # draft_me_core remains failed, but media + draft_focus ran without deadlock
    assert st["crawl"]["done"] == 1
    assert (coord.vault_dir / "wiki" / "me" / "focus.md").exists()


@pytest.mark.asyncio
async def test_start_media_pipeline_restarts_stale_db_run_and_rejects_mismatched_active_sources(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, updated_at)
            VALUES ('run_stale', 'onboarding', 'running', ?, 'crawl', ?, ?, ?)
            """,
            (json.dumps({"sources": ["zhihu"], "media_started": True, "stage_a_done": True}), now, now, now),
        )

    tracker = {"crawl_in_flight": 0, "crawl_max_in_flight": 0, "crawl_last_finished_at": 0.0, "list_calls": [], "fetched_ids": []}
    registry.register_source(
        _StubSocialPlugin(
            "zhihu",
            [ItemRef(external_id="zh:stale1", title="Stale 1", url="https://zhuanlan.zhihu.com/p/stale1", source_id="zhihu")],
            tracker,
            delay=0.05,
            next_cursor="zh_stale1",
        ),
        initial_status="ready",
        default_enabled=True,
    )
    registry.register_source(
        _StubSocialPlugin("weibo", [], tracker, delay=0.01, next_cursor="wb0"),
        initial_status="ready",
        default_enabled=True,
    )

    class _Router:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"Fact {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _Router(), crawl_lock=asyncio.Lock())
    # Even though DB says running/media_started=True with same sources, _media_tasks is empty -> must launch!
    rid = orch.start_media_pipeline(sources=["zhihu"])
    assert rid == "run_stale"
    assert rid in orch._media_tasks and not orch._media_tasks[rid].done()
    # While active, same sources returns idempotently, different sources raises RuntimeError
    assert orch.start_media_pipeline(sources=["zhihu"]) == rid
    with pytest.raises(RuntimeError, match="already has active media crawl"):
        orch.start_media_pipeline(sources=["weibo"])

    st = await asyncio.wait_for(orch.wait_for_run(rid), timeout=3.0)
    assert st["status"] == "completed"
    assert st["crawl"]["done"] == 1


@pytest.mark.asyncio
async def test_resume_unfinished_runs_reuses_live_personal_stage_a_event(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    personal_dir = tmp_path / "personal"
    (personal_dir / "think").mkdir(parents=True)
    (personal_dir / "think" / "note.md").write_text("个人思考原理。\n", encoding="utf-8")

    tracker = {"crawl_in_flight": 0, "crawl_max_in_flight": 0, "crawl_last_finished_at": 0.0, "list_calls": [], "fetched_ids": []}
    registry.register_source(
        _StubSocialPlugin(
            "zhihu",
            [ItemRef(external_id="zh:ev1", title="Event 1", url="https://zhuanlan.zhihu.com/p/ev1", source_id="zhihu")],
            tracker,
            delay=0.01,
            next_cursor="zh_ev1",
        ),
        initial_status="ready",
        default_enabled=True,
    )

    ts: dict[str, float] = {}

    class _Router:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                return SelfMapExtract(methods=["方法"], worldview_points=["观点"], focus_topics=["AI"])
            if schema is PersonalCoreOutput:
                await asyncio.sleep(0.12)
                with db.connect() as conn:
                    row = conn.execute("SELECT id FROM documents WHERE is_self = 1 LIMIT 1").fetchone()
                cite = f"[[{row['id']}@v1#p01]]"
                ts["stage_a_done"] = time.monotonic()
                return PersonalCoreOutput(methodology_md=f"# 方法\n- {cite}\n", worldview_md=f"# 世界观\n- {cite}\n")
            if schema is CurrentFocusOutput:
                ts["stage_b_start"] = time.monotonic()
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="ok")
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is DocumentExtractOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+)@v\d+#([^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}@v1#{m.group(2)}]]" if m else ""
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"Fact {cite}"], summary="s")
            if schema is TopicCompileOutput:
                import re
                m = re.search(r"\[\[([A-Za-z0-9_]+@v\d+#[^\]]+)\]\]", prompt)
                cite = f"[[{m.group(1)}]]" if m else ""
                return TopicCompileOutput(title="AI", body_md=f"# AI\n\n- {cite}\n")
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _Router(), crawl_lock=asyncio.Lock())
    rid = orch.start_personal_import(personal_dir, owner_names=["方汉"])
    await asyncio.sleep(0.02)
    # Mark media_started=True in DB while _personal_tasks[rid] is live, then invoke resume_unfinished_runs
    orch._update_run_config(rid, sources=["zhihu"], media_started=True)
    orig_ev = orch._stage_a_events[rid]
    resumed = await asyncio.wait_for(orch.resume_unfinished_runs(), timeout=3.0)
    assert rid in resumed
    assert orch._stage_a_events[rid] is orig_ev
    st = await asyncio.wait_for(orch.wait_for_run(rid), timeout=3.0)
    assert st["status"] == "completed"
    assert ts["stage_b_start"] >= ts["stage_a_done"]


@pytest.mark.asyncio
async def test_collect_affected_topics_does_not_recompile_when_explicitly_empty(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    doc = ingest_document(
        coord,
        title="Already Compiled",
        body="Body paragraph.",
        source_type="zhihu",
        channel="zhihu",
        origin_ref="https://zhuanlan.zhihu.com/p/compiled",
        canonical_url="https://zhuanlan.zhihu.com/p/compiled",
    )
    coord.save_wiki_page(
        "wiki/topics/ai.md",
        {"id": "topic_ai", "title": "AI", "status": "active"},
        f"# AI\n\n- Fact [[{doc.doc_id}@v1#p01]]\n",
        validate_refs=True,
    )
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO extraction_snapshots(doc_id, doc_hash, prompt_ver, model, extracted_json, created_at)
            VALUES (?, 'h_done', 'v1', 'batch', ?, ?)
            """,
            (doc.doc_id, json.dumps({"doc_id": doc.doc_id, "topics": ["ai"], "compiled_topics": ["ai"], "key_facts": []}), now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, updated_at)
            VALUES ('run_no_recomp', 'sync_and_compile', 'running', ?, 'compile', ?, ?, ?)
            """,
            (json.dumps({"sources": [], "media_started": True, "stage_a_done": True}), now, now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_no_recomp', 'compile', 'rate', ?, 'zhihu', 'done', '{}', '', 0, ?)
            """,
            (doc.doc_id, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_no_recomp', 'compile', 'extract', ?, 'zhihu', 'done', ?, '', 0, ?)
            """,
            (doc.doc_id, json.dumps({"topics": ["ai"], "affected_topics": []}), now),
        )

    class _NoTopicCompileRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is TopicCompileOutput:
                raise AssertionError("TopicCompileOutput must NOT be invoked when affected_topics is []")
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _NoTopicCompileRouter(), crawl_lock=asyncio.Lock())
    assert orch._collect_affected_topics("run_no_recomp") == []
    await orch.resume_unfinished_runs(run_id="run_no_recomp")
    st = orch.get_status("run_no_recomp")
    assert st["status"] == "completed"
    assert st["compile"]["topics_total"] == 0


@pytest.mark.asyncio
async def test_crawl_bookmark_source_redacts_secrets_in_sources_last_error(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)

    class _LeakyErrorZhihu:
        plugin_id = "zhihu"
        display_name = "Zhihu"
        stage = "M2"

        async def check_health(self) -> HealthReport:
            return HealthReport(plugin_id="zhihu", status="auth_required")

        async def list_new_items(self, cursor: str | None) -> ListResult:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                items=[],
                errors=[{"error": "HTTP 401 Authorization: Bearer sk-live-secret999 cookie=Z_C0_SECRET"}],
            )

        async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
            raise AssertionError("Should not fetch when listing fails")

    registry.register_source(_LeakyErrorZhihu(), initial_status="ready", default_enabled=True)

    class _Router:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["AI"])
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(matches=[])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _Router(), crawl_lock=asyncio.Lock())
    rid = orch.start_media_pipeline(sources=["zhihu"])
    st = await orch.wait_for_run(rid)
    assert st["status"] == "completed_with_errors"
    with db.connect() as conn:
        src_row = conn.execute("SELECT health_status, last_error FROM sources WHERE id = 'zhihu'").fetchone()
    assert src_row is not None
    assert src_row["health_status"] == "degraded"
    assert "sk-live-secret999" not in src_row["last_error"]
    assert "Z_C0_SECRET" not in src_row["last_error"]
    assert "[REDACTED]" in src_row["last_error"]


@pytest.mark.asyncio
async def test_start_personal_import_rejects_concurrent_and_supersedes_awaiting_media(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    personal_dir = tmp_path / "personal"
    (personal_dir / "think").mkdir(parents=True)
    (personal_dir / "think" / "note.md").write_text("个人底层思考内容。\n", encoding="utf-8")

    stage_a_gate = asyncio.Event()
    wait_first = {"enabled": True}

    class _SlowPersonalRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                if wait_first["enabled"]:
                    await stage_a_gate.wait()
                return SelfMapExtract(methods=["方法"], worldview_points=["观点"], focus_topics=["AI"])
            if schema is PersonalCoreOutput:
                with db.connect() as conn:
                    row = conn.execute("SELECT id FROM documents WHERE is_self = 1 LIMIT 1").fetchone()
                cite = f"[[{row['id']}@v1#p01]]"
                return PersonalCoreOutput(methodology_md=f"# 方法\n- {cite}\n", worldview_md=f"# 世界观\n- {cite}\n")
            raise AssertionError(f"Unexpected schema: {schema}")

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _SlowPersonalRouter(), crawl_lock=asyncio.Lock())
    run1 = orch.start_personal_import(personal_dir, owner_names=["方汉"])
    await asyncio.sleep(0.02)

    # Concurrent personal import while _personal_tasks is live must raise RuntimeError
    with pytest.raises(RuntimeError, match="already running"):
        orch.start_personal_import(personal_dir, owner_names=["方汉"])

    stage_a_gate.set()
    st1 = await orch.wait_for_run(run1)
    assert st1["status"] == "awaiting_media"

    # Starting a second personal import supersedes the old awaiting_media run
    wait_first["enabled"] = False
    run2 = orch.start_personal_import(personal_dir, owner_names=["方汉"])
    assert run2 != run1
    st1_after = orch.get_status(run1)
    assert st1_after["status"] == "completed"
    st2 = await orch.wait_for_run(run2)
    assert st2["status"] == "awaiting_media"


@pytest.mark.asyncio
async def test_resume_unfinished_runs_explicit_completed_run_is_noop(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, finished_at, updated_at)
            VALUES ('run_done', 'sync_and_compile', 'completed', ?, 'completed', ?, ?, ?, ?)
            """,
            (json.dumps({"sources": ["zhihu"], "media_started": True, "stage_a_done": True}), now, now, now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_done', 'compile', 'digest', 'today', '', 'done', '{}', '', 0, ?)
            """,
            (now,),
        )

    class _FailIfCalledRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            raise AssertionError("LLM must NOT be called when resuming an already completed run")

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _FailIfCalledRouter(), crawl_lock=asyncio.Lock())
    resumed = await orch.resume_unfinished_runs(run_id="run_done", retry_failed=True)
    assert resumed == []
    st = orch.get_status("run_done")
    assert st["status"] == "completed"
    assert st["finished_at"] == now


@pytest.mark.asyncio
async def test_retry_checkpoint_compiles_affected_topics_and_rebuilds_index(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    items = [
        ItemRef(external_id="zh:retry1", title="失败后重试文章", url="https://zhuanlan.zhihu.com/p/retry1", source_id="zhihu"),
    ]
    should_fail = {"zh:retry1": True}

    class _RetryZhihu:
        plugin_id = "zhihu"
        display_name = "Zhihu"
        stage = "M2"

        async def check_health(self) -> HealthReport:
            return HealthReport(plugin_id="zhihu", status="ready")

        async def list_new_items(self, cursor: str | None) -> ListResult:
            return ListResult(outcome=SyncOutcome.SUCCESS, items=list(items), next_cursor="zh_r1")

        async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
            if should_fail.get(item.external_id):
                return FetchedContent(outcome=SyncOutcome.CONTENT_FETCH_FAILED, error="transient 503")
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body="# 重试成功\n\nAgent Retry 专题的关键技术实践。\n",
                canonical_url=item.url,
            )

    registry.register_source(_RetryZhihu(), initial_status="ready", default_enabled=True)

    class _TopicRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is RatingOutput:
                return RatingOutput(score=5, reason="very good")
            if schema is FocusBatchClassifyOutput:
                with db.connect() as conn:
                    focus_ids = [str(r["id"]) for r in conn.execute("SELECT id FROM focus_items").fetchall()]
                    docs = [str(r["id"]) for r in conn.execute("SELECT id FROM documents WHERE is_self = 0").fetchall()]
                matches = [
                    DocFocusMatch(doc_id=did, focus_ids=focus_ids[:1], reason="retry match")
                    for did in docs
                    if did in prompt
                ]
                return FocusBatchClassifyOutput(matches=matches)
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["Agent Retry"])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    save_profile_cards(
        coord,
        "focus",
        [ProfileCard(id="foc_retry", title="Agent Retry", bucket="current_focus")],
    )
    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _TopicRouter(), crawl_lock=asyncio.Lock())
    run_id = orch.start_media_pipeline(sources=["zhihu"])
    st_fail = await orch.wait_for_run(run_id)
    assert st_fail["status"] == "completed_with_errors"
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM document_focus_tags").fetchone()[0] == 0

    should_fail["zh:retry1"] = False
    retried = await orch.retry_checkpoint(run_id, "crawl_item", "zhihu:zh:retry1")
    assert retried["checkpoint"]["status"] == "done"
    assert retried["run"]["status"] == "completed"
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM document_focus_tags").fetchone()[0] == 1
    assert "Agent Retry" in (coord.vault_dir / "wiki" / "index.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_get_status_empty_sources_completed_and_multisource_discovering(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)

    class _NoopFocusRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is CurrentFocusOutput:
                return CurrentFocusOutput(focus_current=["Empty"])
            if schema is RecommendRankOutput:
                return RecommendRankOutput(items=[])
            return ProposalCheckOutput(material_change=False)

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _NoopFocusRouter(), crawl_lock=asyncio.Lock())
    run_empty = orch.start_media_pipeline(sources=[])
    st_empty = await orch.wait_for_run(run_empty)
    assert st_empty["status"] == "completed"
    assert st_empty["crawl"]["percent"] == 100.0
    crawl_stage = {s["stage"]: s for s in st_empty["stages"]}["crawl"]
    assert crawl_stage["status"] == "done"

    # Multi-source discovering: rss crawl_item is done while zhihu crawl_list is still pending -> crawl stage must NOT be "done"
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, config_json, current_stage, created_at, started_at, updated_at)
            VALUES ('run_multi', 'sync_and_compile', 'running', ?, 'crawl', ?, ?, ?)
            """,
            (json.dumps({"sources": ["rss", "zhihu"], "media_started": True, "stage_a_done": True}), now, now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_multi', 'crawl', 'crawl_item', 'rss_feed:src1', 'rss', 'done', '{"entries_indexed": 5}', '', 0, ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, source_id, status, detail_json, error_msg, retry_count, updated_at)
            VALUES ('run_multi', 'crawl', 'crawl_list', 'zhihu', 'zhihu', 'pending', '{}', '', 0, ?)
            """,
            (now,),
        )

    st_multi = orch.get_status("run_multi")
    multi_crawl_stage = {s["stage"]: s for s in st_multi["stages"]}["crawl"]
    assert multi_crawl_stage["status"] == "running"


@pytest.mark.asyncio
async def test_stage_a_methodology_worldview_reports_live_compile_progress(tmp_path: Path):
    _, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    pdir = tmp_path / "personal"
    (pdir / "think").mkdir(parents=True)
    big_para = "长期主义与系统化方法论复盘记录。" * 100
    for i in range(4):
        (pdir / "think" / f"note_{i}.md").write_text(f"# 思考 {i}\n\n{big_para}\n\n{big_para}\n", encoding="utf-8")

    in_reduce_gate = asyncio.Event()
    release_reduce = asyncio.Event()

    class _SlowStageARouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                await asyncio.sleep(0.02)
                return SelfMapExtract(methods=["方法A"], worldview_points=["世界观B"], focus_topics=[])
            if schema is PersonalCoreOutput:
                in_reduce_gate.set()
                await release_reduce.wait()
                return PersonalCoreOutput(
                    methodology_md="# 我的方法论\n\n基于实验的迭代框架。\n",
                    worldview_md="# 我的世界观\n\n技术周期判断。\n",
                )
            raise AssertionError(f"Unexpected schema {schema}")

    orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, _SlowStageARouter(), crawl_lock=asyncio.Lock())
    run_id = orch.start_personal_import(pdir, owner_names=["方汉"])

    await asyncio.wait_for(in_reduce_gate.wait(), timeout=5.0)
    mid = orch.get_status(run_id)
    assert mid["compile"]["total"] >= 2
    assert mid["compile"]["done"] >= 1
    assert mid["compile"]["done"] < mid["compile"]["total"]
    assert mid["compile"]["running"] is True
    assert mid["compile"]["me_core_running"] is True
    assert mid["compile"]["me_core_total"] >= 2
    assert mid["compile"]["me_core_done"] >= 1
    assert mid["compile"]["me_core_phase"]
    core_stage = {s["stage"]: s for s in mid["stages"]}["draft_me_core"]
    assert core_stage["status"] == "running"
    assert core_stage["total"] == mid["compile"]["me_core_total"]
    assert core_stage["done"] == mid["compile"]["me_core_done"]

    release_reduce.set()
    final = await orch.wait_for_run(run_id)
    assert final["status"] == "awaiting_media"
    assert final["compile"]["me_core_done"] == final["compile"]["me_core_total"]
    assert final["compile"]["done"] == final["compile"]["total"]
    assert final["compile"]["percent"] == 100.0
    assert final["compile"]["running"] is False


@pytest.mark.asyncio
async def test_llm_router_usage_persists_model_tps_run_and_history_tokens(tmp_path: Path):
    import httpx
    from doraku.llm.router import LLMRouter

    cfg, db, coord, logger, bus, registry, rss_plugin = _make_env(tmp_path)
    (cfg.runtime_dir / "env").mkdir(parents=True, exist_ok=True)
    (cfg.runtime_dir / "env" / "secrets.env").write_text("DEEPSEEK_TOKEN=sk-test-token\n", encoding="utf-8")

    # Seed historical usage from a previous run
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO llm_usage(
                run_id, stage, model, schema_name,
                prompt_tokens, completion_tokens, total_tokens,
                duration_ms, tps, created_at
            ) VALUES ('run_old', 'draft_me_core', 'deepseek-chat', 'SelfMapExtract', 3500, 1500, 5000, 10000, 150.0, ?)
            """,
            (now,),
        )

    pdir = tmp_path / "personal_tokens"
    (pdir / "think").mkdir(parents=True)
    (pdir / "think" / "note.md").write_text("# 原则\n\n长期复盘与数据验证。\n", encoding="utf-8")

    call_idx = 0

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        payload = json.loads(request.content.decode("utf-8"))
        sys_msg = payload["messages"][0]["content"]
        if "PersonalCoreOutput" in sys_msg or "methodology_md" in sys_msg:
            content = json.dumps(
                {
                    "methodology_md": "# 我的方法论\n\n坚持数据验证。\n",
                    "worldview_md": "# 我的世界观\n\n重视技术周期。\n",
                },
                ensure_ascii=False,
            )
            usage = {"prompt_tokens": 800, "completion_tokens": 300, "total_tokens": 1100}
        else:
            content = json.dumps(
                {"methods": ["数据验证"], "worldview_points": ["技术周期"], "focus_topics": []},
                ensure_ascii=False,
            )
            usage = {"prompt_tokens": 600, "completion_tokens": 200, "total_tokens": 800}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)) as mock_client:
        real_router = LLMRouter(cfg, cfg.runtime_dir, logger, db=db, client=mock_client)
        orch = PipelineOrchestrator(db, coord, logger, bus, registry, rss_plugin, real_router, crawl_lock=asyncio.Lock())
        run_id = orch.start_personal_import(pdir, owner_names=["方汉"])
        final = await orch.wait_for_run(run_id)

    llm = final["compile"]["llm"]
    assert llm["model"] == cfg.batch_model.llm_model
    assert llm["tps"] > 0
    assert llm["avg_tps"] > 0
    assert llm["run_calls"] == 2
    assert llm["run_prompt_tokens"] == 1400
    assert llm["run_completion_tokens"] == 500
    assert llm["run_total_tokens"] == 1900
    assert llm["history_calls"] == 3
    assert llm["history_total_tokens"] == 6900

