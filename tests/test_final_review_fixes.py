from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from doraku.agent.chat import ChatService
from doraku.agent.pi_rpc import PiRpcClient, PiRpcEvent, PiSandboxPolicy
from doraku.agent.works import WorkService
from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.daemon.jobs import JobContext, JobEventBus, JobPhase, JobRunner
from doraku.daemon.service import render_systemd_unit, run_doctor
from doraku.ingest.dedup import ingest_document
from doraku.ingest.files import import_url
from doraku.ingest.personal import parse_interview_blocks
from doraku.ingest.plugins.base import ItemRef, SyncOutcome
from doraku.ingest.plugins.rss import RssSourcePlugin, import_opml
from doraku.llm.proposals import apply_proposal_action, list_due_predictions
from doraku.llm.recommend import RecommendItemSignal, RecommendRankOutput, build_today_recommendations
from doraku.llm.wiki_compiler import (
    DocumentExtractOutput,
    TopicCompileOutput,
    compile_documents_incrementally,
)
from doraku.observability.logger import StructuredLogger, redact_payload
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database


def _make_coord(tmp_path: Path) -> tuple[DorakuConfig, Database, StorageCoordinator, StructuredLogger]:
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(cfg.logs_dir, mirror_stdout=False)
    return cfg, db, coord, logger


@pytest.mark.asyncio
async def test_c1_local_today_aligns_recommend_feed_widgets_and_predictions(tmp_path: Path, monkeypatch):
    # 2026-12-01 23:30 UTC == 2026-12-02 07:30 Asia/Shanghai
    from doraku.config import local_today

    fake_now = datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)
    assert local_today("Asia/Shanghai", now=fake_now).isoformat() == "2026-12-02"

    cfg, db, coord, _ = _make_coord(tmp_path)
    cfg.timezone = "Asia/Shanghai"
    doc = ingest_document(
        coord,
        title="Cross-midnight CST test",
        body="Body paragraph for CST recommendation.",
        source_type="rss",
        channel="rss",
        origin_ref="f1",
    )

    class _FakeRankRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            return RecommendRankOutput(
                items=[RecommendItemSignal(doc_id=doc.doc_id, topic="ai", focus_relevance=0.9, novelty=0.8)]
            )

    monkeypatch.setattr("doraku.config._utc_now", lambda: fake_now)
    recs = await build_today_recommendations(coord, _FakeRankRouter(), timezone_name="Asia/Shanghai")
    assert len(recs) == 1
    with db.connect() as conn:
        rec_date = conn.execute("SELECT rec_date FROM daily_recommendations LIMIT 1").fetchone()["rec_date"]
        conn.execute(
            "INSERT INTO predictions(id, title, statement, confidence, deadline, review_status, rel_path, created_at, updated_at) "
            "VALUES ('pred_cst', 'CST Pred', 'stmt', 0.8, '2026-12-02', 'pending', 'wiki/me/predictions/pred_cst.md', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )
    assert rec_date == "2026-12-02"
    due = list_due_predictions(db, timezone_name="Asia/Shanghai")
    assert len(due) == 1 and due[0]["id"] == "pred_cst"

    app = create_app(cfg, llm_router=_FakeRankRouter(), enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {app.state.session_token}"}
        feed_res = client.get("/api/v1/feed/today", headers=headers)
        assert feed_res.status_code == 200
        assert feed_res.json()["date"] == "2026-12-02"
        assert feed_res.json()["items"][0]["rank_order"] == 1
        assert feed_res.json()["sidebar"]["due_predictions"] == 1
        cards_res = client.get("/api/v1/widgets/cards", headers=headers)
        assert cards_res.status_code == 200
        today_card = next(c for c in cards_res.json() if c["card_id"] == "today_reading")
        assert today_card["badge_count"] == 1


@pytest.mark.asyncio
async def test_c2_job_runner_concurrent_run_until_idle_runs_job_once(tmp_path: Path):
    _, db, _, logger = _make_coord(tmp_path)
    runner = JobRunner(db, logger, JobEventBus())
    calls = 0
    in_flight = 0
    max_in_flight = 0

    async def _slow_handler(ctx: JobContext) -> dict[str, Any]:
        nonlocal calls, in_flight, max_in_flight
        calls += 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return {"ok": True}

    runner.register_handler("slow_job", _slow_handler)
    runner.enqueue("slow_job", {"n": 1})
    runner.enqueue("slow_job", {"n": 2})
    await asyncio.gather(runner.run_until_idle(), runner.run_until_idle(), runner.run_until_idle())
    assert calls == 2
    assert max_in_flight == 1
    assert hasattr(runner, "_run_lock")


@pytest.mark.asyncio
async def test_c3_pi_rpc_attaches_sandbox_extension_and_hashes_skills_and_binary_files(tmp_path: Path):
    cfg, _, coord, logger = _make_coord(tmp_path)
    (coord.vault_dir / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    skill_file = coord.vault_dir / "skills" / "demo" / "SKILL.md"
    skill_file.write_text("original skill", encoding="utf-8")
    (coord.vault_dir / "works" / "w1").mkdir(parents=True, exist_ok=True)
    pptx_file = coord.vault_dir / "works" / "w1" / "deck.pptx"
    pptx_file.write_bytes(b"PK\x03\x04initial")

    staging = tmp_path / "rt" / "staging" / "s1"
    sandbox = PiSandboxPolicy(coord.vault_dir, staging)
    before = sandbox.snapshot_vault_hashes()
    assert "skills/demo/SKILL.md" in before
    assert "works/w1/deck.pptx" in before

    pptx_file.write_bytes(b"PK\x03\x04tampered")
    after = sandbox.snapshot_vault_hashes()
    assert after != before

    # Verify PiRpcClient writes and passes a real --extension guard script
    pi_cfg = tmp_path / "pi-config"
    captured_argv: list[str] = []

    fake_pi = tmp_path / "fake_pi.py"
    fake_pi.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "open(sys.argv[0] + '.argv', 'w').write(json.dumps(sys.argv[1:]))\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    print(json.dumps({'type': 'response', 'id': req['id'], 'success': True}), flush=True)\n",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    client = PiRpcClient(fake_pi, pi_cfg, sandbox, logger)
    await client.start("sudocode-claude", "claude-sonnet-5-5")
    try:
        _ = [e async for e in client.prompt("hi")]
    finally:
        await client.close()

    import json

    captured_argv = json.loads((tmp_path / "fake_pi.py.argv").read_text(encoding="utf-8"))
    assert "--extension" in captured_argv
    ext_path = Path(captured_argv[captured_argv.index("--extension") + 1])
    assert ext_path.exists()
    ext_src = ext_path.read_text(encoding="utf-8")
    assert 'pi.on("tool_call"' in ext_src
    assert "DORAKU_STAGING_DIR" in ext_src
    assert "block: true" in ext_src


@pytest.mark.asyncio
async def test_c4_chat_service_preserves_multiturn_history_and_blocks_ref_traversal(tmp_path: Path):
    _, db, coord, logger = _make_coord(tmp_path)
    secret_file = tmp_path / "vault" / "raw" / "secret.md"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_text("TOP_SECRET_RAW_DATA", encoding="utf-8")

    prompts_seen: list[str] = []

    class _FakePi:
        async def start(self, provider: str, model: str) -> None:
            pass

        async def prompt(self, text: str):
            prompts_seen.append(text)
            yield PiRpcEvent(type="delta", payload={"delta": f"reply-{len(prompts_seen)}"})
            yield PiRpcEvent(type="response", payload={"success": True})

        async def close(self) -> None:
            pass

    svc = ChatService(coord, db, lambda sb: _FakePi(), logger)
    sess = svc.create_session(
        "Multi-turn",
        context_refs=[
            {"type": "viewpoint", "id": "../../../raw/secret"},
            {"type": "topic", "id": "../../raw/secret"},
        ],
    )
    _ = [e async for e in svc.send_message(sess["id"], "记住暗语：量子灯塔")]
    _ = [e async for e in svc.send_message(sess["id"], "刚才的暗语是什么？")]

    assert "TOP_SECRET_RAW_DATA" not in prompts_seen[0]
    assert "TOP_SECRET_RAW_DATA" not in prompts_seen[1]
    assert "量子灯塔" in prompts_seen[1]
    assert "reply-1" in prompts_seen[1]


def test_c5_database_connect_closes_connection_on_context_exit(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    db.init_schema()
    with db.connect() as conn:
        conn.execute("SELECT 1").fetchone()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_c6_systemd_unit_quotes_paths_with_spaces():
    unit = render_systemd_unit(
        ctl_script=Path("/tmp/my doraku/doraku-ctl.sh"),
        vault_dir=Path("/tmp/我的 知识库/doraku vault"),
        runtime_dir=Path("/tmp/my rt"),
    )
    assert 'Environment="DORAKU_VAULT_DIR=/tmp/我的 知识库/doraku vault"' in unit
    assert 'Environment="DORAKU_RUNTIME_DIR=/tmp/my rt"' in unit
    assert 'ExecStart="/tmp/my doraku/doraku-ctl.sh" serve' in unit


@pytest.mark.asyncio
async def test_c7_rss_backoff_audio_url_skip_cursor_and_single_source_sync(tmp_path: Path):
    cfg, db, coord, logger = _make_coord(tmp_path)
    opml = """<?xml version="1.0" encoding="UTF-8"?>
    <opml version="2.0"><body>
      <outline text="Feed A" type="rss" xmlUrl="https://a.example/rss" />
      <outline text="Feed B" type="rss" xmlUrl="https://b.example/rss" />
    </body></opml>"""
    import_opml(db, opml)

    with db.connect() as conn:
        rows = conn.execute("SELECT id, url FROM sources ORDER BY url").fetchall()
    src_a_id = rows[0]["id"]

    feed_a_attempts = 0
    feed_b_hits = 0
    audio_hits = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal feed_a_attempts, feed_b_hits, audio_hits
        url = str(request.url)
        if url == "https://a.example/rss":
            feed_a_attempts += 1
            if feed_a_attempts == 1:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(
                200,
                text=(
                    "<rss version='2.0'><channel><title>A</title>"
                    "<item><title>Ep1</title><guid>ep1</guid><link>https://cdn.example/ep1.mp3</link>"
                    "<description>Show notes for episode 1</description></item>"
                    "</channel></rss>"
                ),
            )
        if url == "https://b.example/rss":
            feed_b_hits += 1
            return httpx.Response(200, text="<rss version='2.0'><channel><title>B</title></channel></rss>")
        if url.endswith(".mp3"):
            audio_hits += 1
            return httpx.Response(200, content=b"\x00" * 1024)
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        plugin = RssSourcePlugin(db, logger, client=client, retry_backoff_base=0.01)
        res = await plugin.list_new_items(cursor=None, source_ids=[src_a_id])
        assert res.outcome == SyncOutcome.SUCCESS
        assert feed_a_attempts == 2  # Retried 503 with backoff!
        assert feed_b_hits == 0  # Scoped strictly to src_a_id!
        assert len(res.items) == 1

        # Cursor must NOT be prematurely written before caller confirms item processing
        with db.connect() as conn:
            cur_row = conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = ?", (src_a_id,)).fetchone()
        assert cur_row is None

        # Direct .mp3 link without <enclosure> must still skip binary download
        fetched = await plugin.fetch_item_content(res.items[0])
        assert fetched.outcome == SyncOutcome.SUCCESS
        assert audio_hits == 0
        assert "ep1.mp3" in fetched.body

        # Commit cursor then re-list -> already seen item filtered out
        plugin.commit_source_cursor(src_a_id, res.items[0].external_id)
        res2 = await plugin.list_new_items(cursor="existing", source_ids=[src_a_id])
        assert res2.items == []


@pytest.mark.asyncio
async def test_i1_work_service_resolves_gpt_provider_and_blocks_finalized_reexport(tmp_path: Path):
    _, _, coord, logger = _make_coord(tmp_path)
    doc = ingest_document(coord, title="Source", body="Evidence paragraph.", source_type="upload", channel="manual", origin_ref="s.md")
    started_pairs: list[tuple[str, str]] = []

    class _FakeWorkPi:
        def __init__(self, sb: PiSandboxPolicy) -> None:
            self.sb = sb

        async def start(self, provider: str, model: str) -> None:
            started_pairs.append((provider, model))

        async def prompt(self, text: str):
            (self.sb.staging_dir / "source.md").write_text(
                f"---\ntitle: GPT Deck\nwork_type: ppt\n---\n\n## P01\nRef [[{doc.doc_id}@v1#p01]]\n",
                encoding="utf-8",
            )
            import zipfile

            with zipfile.ZipFile(self.sb.staging_dir / "deck.pptx", "w") as zf:
                zf.writestr("[Content_Types].xml", "<Types/>")
            yield PiRpcEvent(type="delta", payload={"delta": "done"})
            yield PiRpcEvent(type="response", payload={"success": True})

        async def close(self) -> None:
            pass

    svc = WorkService(coord, lambda sb: _FakeWorkPi(sb), logger)
    events = [
        e
        async for e in svc.generate_work(
            "ppt",
            "speech-ppt",
            topic="GPT Deck",
            audience="Team",
            duration_min=10,
            viewpoint_refs=[],
            model="gpt-6.2-sol",
        )
    ]
    assert started_pairs[-1] == ("sudocode-gpt", "gpt-6.2-sol")
    work_id = events[-1]["work_id"]
    svc.finalize_work(work_id)

    reexp_events = [e async for e in svc.reexport_pptx(work_id)]
    assert reexp_events[-1]["type"] == "error"
    assert len(started_pairs) == 1  # Pi must NOT have been started for finalized work!


def test_i2_interview_parser_ignores_leading_timestamp_and_image_data_uri():
    text = (
        "方汉：第一段观点。\n\n"
        "(00:02:30) 方汉：带行首时间戳的本人发言。\n\n"
        "![](data:image/png;base64,iVBORw0KGgo=)\n\n"
        "继续本人的无前缀自然段。\n\n"
        "<https://example.com/article>\n\n"
        "再次继续本人的自然段。\n"
    )
    blocks = parse_interview_blocks(text, owner_names=["方汉"])
    roles = [(b.snippet[:12], b.speaker_role, b.timestamp) for b in blocks]
    # None of the owner paragraphs should ever be misclassified as interviewer!
    assert blocks[0].speaker_role == "self"
    assert blocks[1].speaker_role == "self" and blocks[1].timestamp == "00:02:30"
    assert blocks[3].speaker_role == "self", roles
    assert blocks[5].speaker_role == "self", roles


@pytest.mark.asyncio
async def test_i3_cold_start_screens_before_ingesting_and_fetches_selected_content(tmp_path: Path):
    cfg, db, coord, logger = _make_coord(tmp_path)
    from doraku.ingest.personal import import_personal_file

    sp_file = tmp_path / "20260101-演讲稿.md"
    sp_file.write_text("我始终认为第一性原理很重要。\n", encoding="utf-8")
    sp_doc = import_personal_file(coord, sp_file, owner_names=["方汉"], source_type="personal_speech")

    from doraku.llm.cold_start import ColdStartSynthesisOutput, SelfMapExtract
    from doraku.llm.rating import RatingOutput, RssScreenOutput

    class _FakeRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                return SelfMapExtract(methods=["第一性原理"], worldview_points=["重视底层"], focus_topics=["AI"])
            if schema is ColdStartSynthesisOutput:
                return ColdStartSynthesisOutput(
                    methodology_md=f"# 方法\n内容 [[{sp_doc.doc_id}@v1#p01]]",
                    worldview_md=f"# 世界观\n内容 [[{sp_doc.doc_id}@v1#p01]]",
                    focus_current=["AI 工程"],
                )
            if schema is RssScreenOutput:
                # Select only item_2 out of 3 candidates
                return RssScreenOutput(selected_ids=["item_2"])
            if schema is RatingOutput:
                return RatingOutput(score=4, reason="High quality")
            raise AssertionError(f"Unexpected schema {schema}")

    app = create_app(cfg, llm_router=_FakeRouter(), enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app):
        c = app.state.container
        fetched_urls: list[str] = []

        async def _fake_list_new_items(cursor=None, source_ids=None):
            from doraku.ingest.plugins.base import ListResult

            return ListResult(
                outcome=SyncOutcome.SUCCESS,
                items=[
                    ItemRef(external_id="item_1", title="Noise 1", url="https://ex.com/1", source_id="s1", summary="short 1"),
                    ItemRef(external_id="item_2", title="Signal 2", url="https://ex.com/2", source_id="s1", summary="short 2"),
                    ItemRef(external_id="item_3", title="Noise 3", url="https://ex.com/3", source_id="s1", summary="short 3"),
                ],
                next_cursor="c1",
            )

        async def _fake_fetch(item: ItemRef):
            from doraku.ingest.plugins.base import FetchedContent

            fetched_urls.append(item.url)
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body="FULL FETCHED BODY FOR " + item.title,
                canonical_url=item.url,
            )

        c.rss_plugin.list_new_items = _fake_list_new_items
        c.rss_plugin.fetch_item_content = _fake_fetch

        # screen_rss_items unit helper still screens candidates in memory
        from doraku.llm.rating import screen_rss_items

        listed = await _fake_list_new_items()
        screened = await screen_rss_items(listed.items, _FakeRouter(), "AI 工程", max_selected=5)
        assert [it.external_id for it in screened] == ["item_2"]

        # onboarding_cold_start obeys RSS headline-only policy: indexes into rss_entries, never fetches bodies or writes documents
        c.runner.enqueue("onboarding_cold_start", {})
        await c.runner.run_until_idle()

        assert fetched_urls == []
        with c.db.connect() as conn:
            rss_docs = conn.execute("SELECT title FROM documents WHERE source_type = 'rss'").fetchall()
            rss_entries = conn.execute("SELECT title FROM rss_entries ORDER BY external_id").fetchall()
        assert rss_docs == []
        assert [r["title"] for r in rss_entries] == ["Noise 1", "Signal 2", "Noise 3"]


def test_i4_reconcile_external_edits_preserves_fts_scope_and_syncs_viewpoints(tmp_path: Path):
    _, db, coord, _ = _make_coord(tmp_path)
    coord.save_wiki_page(
        "wiki/topics/ai.md",
        {"id": "topic_ai", "title": "AI 原标题", "status": "active"},
        "# AI 原标题\n\n初始正文。\n",
        validate_refs=False,
    )
    vp_rel = "wiki/me/viewpoints/vp_ext.md"
    coord.save_wiki_page(
        vp_rel,
        {
            "id": "vp_ext",
            "title": "旧观点标题",
            "current_version": 1,
            "status": "active",
            "versions": [{"version": 1, "statement": "旧表述", "conditions": "旧条件", "effective_from": "2026-01-01"}],
        },
        "# 旧观点标题\n\n旧表述\n",
        validate_refs=False,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at) "
            "VALUES ('vp_ext', '旧观点标题', 1, 'active', '[]', ?, '2026-01-01', '2026-01-01')",
            (vp_rel,),
        )

    # Simulate external editor modifying both files
    (coord.vault_dir / "wiki/topics/ai.md").write_text(
        "---\nid: topic_ai\ntitle: AI 外部改写标题\nstatus: active\n---\n\n# AI 外部改写标题\n\n量子外部新增正文。\n",
        encoding="utf-8",
    )
    (coord.vault_dir / vp_rel).write_text(
        "---\nid: vp_ext\ntitle: 外部改写观点标题\ncurrent_version: 1\nstatus: archived\nversions:\n  - version: 1\n    statement: 外部改写表述\n    conditions: 外部条件\n    effective_from: '2026-01-01'\n---\n\n# 外部改写观点标题\n",
        encoding="utf-8",
    )

    changed = coord.reconcile_external_edits()
    assert "wiki/topics/ai.md" in changed
    assert vp_rel in changed

    with db.connect() as conn:
        fts_rows = conn.execute("SELECT scope, title FROM search_fts WHERE doc_id = 'topic_ai'").fetchall()
        vp_row = conn.execute("SELECT title, status FROM viewpoints WHERE id = 'vp_ext'").fetchone()
    assert len(fts_rows) == 1
    assert fts_rows[0]["scope"] == "wiki/topics"
    assert vp_row["title"] == "外部改写观点标题" and vp_row["status"] == "archived"


@pytest.mark.asyncio
async def test_i5_wiki_compiler_stage3_failure_retried_cleanly(tmp_path: Path):
    _, _, coord, _ = _make_coord(tmp_path)
    d1 = ingest_document(coord, title="D1", body="Fact one.", source_type="upload", channel="manual", origin_ref="1.md")
    d2 = ingest_document(coord, title="D2", body="Fact two.", source_type="upload", channel="manual", origin_ref="2.md")
    coord.save_wiki_page("wiki/topics/ai.md", {"id": "topic_ai", "title": "AI"}, f"# AI\n\nOld [[{d1.doc_id}@v1#p01]]\n")

    class _FailingStage3Router:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is DocumentExtractOutput:
                return DocumentExtractOutput(topics=["ai"], key_facts=[f"New fact [[{d2.doc_id}@v1#p01]]"], summary="s")
            raise RuntimeError("Transient Stage 3 timeout")

    with pytest.raises(RuntimeError, match="Stage 3"):
        await compile_documents_incrementally(coord, _FailingStage3Router(), [d2.doc_id])

    class _RecoveredRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is TopicCompileOutput:
                return TopicCompileOutput(title="AI Updated", body_md=f"# AI Updated\n\nMerged [[{d2.doc_id}@v1#p01]]\n")
            raise AssertionError("Should reuse cached extraction snapshot")

    res = await compile_documents_incrementally(coord, _RecoveredRouter(), [d2.doc_id])
    assert res["reused"] == 1
    assert "wiki/topics/ai.md" in res["updated_topics"]
    assert d2.doc_id in (coord.vault_dir / "wiki/topics/ai.md").read_text(encoding="utf-8")


def test_i6_proposal_action_idempotency_bracket_strip_and_api_422(tmp_path: Path):
    cfg, db, coord, _ = _make_coord(tmp_path)
    doc = ingest_document(coord, title="D", body="Body.", source_type="upload", channel="m", origin_ref="d.md")
    now = "2026-12-02T00:00:00Z"

    # Proposal with double-bracketed ref [[doc@v1#p01]]
    coord.save_wiki_page(
        "wiki/proposals/prop_ok.md",
        {"id": "prop_ok", "title": "P1", "status": "pending", "evidence_refs": [f"[[{doc.doc_id}@v1#p01]]"]},
        f"Body [[{doc.doc_id}@v1#p01]]\n",
    )
    # revise_viewpoint missing target_id
    coord.save_wiki_page(
        "wiki/proposals/prop_notarget.md",
        {"id": "prop_notarget", "title": "P2", "status": "pending"},
        "Body\n",
        validate_refs=False,
    )
    # Broken citation proposal
    coord.save_wiki_page(
        "wiki/proposals/prop_badcite.md",
        {"id": "prop_badcite", "title": "P3", "status": "pending"},
        "Body\n",
        validate_refs=False,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO proposals(id, proposal_type, status, target_id, title, old_statement, proposed_statement, evidence_refs_json, rel_path, created_at, updated_at) "
            "VALUES ('prop_ok', 'new_viewpoint', 'pending', '', 'P1', '', 'Stmt 1', ?, 'wiki/proposals/prop_ok.md', ?, ?)",
            (f'["[[{doc.doc_id}@v1#p01]]"]', now, now),
        )
        conn.execute(
            "INSERT INTO proposals(id, proposal_type, status, target_id, title, old_statement, proposed_statement, evidence_refs_json, rel_path, created_at, updated_at) "
            "VALUES ('prop_notarget', 'revise_viewpoint', 'pending', '', 'P2', '', 'Stmt 2', '[]', 'wiki/proposals/prop_notarget.md', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO proposals(id, proposal_type, status, target_id, title, old_statement, proposed_statement, evidence_refs_json, rel_path, created_at, updated_at) "
            "VALUES ('prop_badcite', 'new_viewpoint', 'pending', '', 'P3', '', 'Stmt 3', '[\"doc_missing@v1#p99\"]', 'wiki/proposals/prop_badcite.md', ?, ?)",
            (now, now),
        )

    res = apply_proposal_action(coord, "prop_ok", action="approve")
    vp_text = (coord.vault_dir / res["rel_path"]).read_text(encoding="utf-8")
    assert "[[[[" not in vp_text and f"[[{doc.doc_id}@v1#p01]]" in vp_text

    # Re-approving must fail idempotency check
    with pytest.raises(ValueError, match="already"):
        apply_proposal_action(coord, "prop_ok", action="approve")

    # revise_viewpoint without target_id must raise ValueError instead of creating new vp
    with pytest.raises(ValueError, match="target_id"):
        apply_proposal_action(coord, "prop_notarget", action="approve")

    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {app.state.session_token}"}
        r409 = client.post("/api/v1/proposals/prop_ok/action", json={"action": "approve"}, headers=headers)
        assert r409.status_code == 409
        r422 = client.post("/api/v1/proposals/prop_badcite/action", json={"action": "approve"}, headers=headers)
        assert r422.status_code == 422


@pytest.mark.asyncio
async def test_i7_import_url_falls_back_to_agent_reach_on_fetch_failure(tmp_path: Path):
    _, _, coord, _ = _make_coord(tmp_path)

    async def _failing_fetcher(url: str) -> str:
        raise RuntimeError("403 blocked")

    class _FakeAgentReach:
        async def run_cli(self, args: list[str], *, timeout: float = 45.0) -> dict[str, Any]:
            return {"returncode": 0, "stdout": "# Fallback Title\n\nContent fetched cleanly via Agent-Reach fallback.\n", "stderr": ""}

    res = await import_url(
        coord,
        "https://protected.example/post",
        fetcher=_failing_fetcher,
        agent_reach=_FakeAgentReach(),
    )
    assert res.doc_id.startswith("doc_")
    saved = (coord.vault_dir / res.rel_path).read_text(encoding="utf-8")
    assert "Agent-Reach fallback" in saved


def test_i8_i9_i10_api_contracts_wiki_allowlist_widget_host_and_cookie_redaction(tmp_path: Path):
    # I10: Full multi-cookie string redaction
    redacted = redact_payload("Cookie: sid=secret123; csrf=secret456; theme=dark")
    assert "secret123" not in redacted and "secret456" not in redacted

    # I10: doctor finds packaged static/ even when repo_root has no src/
    cfg, db, coord, _ = _make_coord(tmp_path)
    cfg.host = "0.0.0.0"
    doc_report = run_doctor(cfg=cfg, repo_root=tmp_path / "nonexistent_repo")
    assert doc_report["static_webgui"]["ok"] is True

    # I8: related_docs + full paragraph text + PATCH /config hot-sync + widgets 127.0.0.1 + I9 wiki allowlist
    long_para = "这是一段超过三百字的完整原文段落。" + ("技术细节分析内容" * 40)
    d1 = ingest_document(
        coord,
        title="Cluster Lead",
        body=long_para,
        source_type="rss",
        channel="rss",
        origin_ref="f1",
    )
    d2 = ingest_document(
        coord,
        title="Cluster Followup",
        body="Another angle on the same event.",
        source_type="rss",
        channel="rss",
        origin_ref="f2",
    )
    with db.connect() as conn:
        conn.execute(
            "UPDATE documents SET evidence_cluster_id = 'cluster_x' WHERE id IN (?, ?)",
            (d1.doc_id, d2.doc_id),
        )
    from doraku.config import local_today

    today_str = local_today(cfg.timezone).isoformat()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO daily_recommendations(rec_date, doc_id, rank_order, topic_key, reason, bucket, score, created_at) "
            "VALUES (?, ?, 1, 'ai', 'Lead reason', 'primary', 0.9, '2026-12-02T00:00:00Z')",
            (today_str, d1.doc_id),
        )

    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {app.state.session_token}"}

        # Related docs returned for cluster
        feed = client.get("/api/v1/feed/today", headers=headers).json()
        assert len(feed["items"][0]["related_docs"]) == 1
        assert feed["items"][0]["related_docs"][0]["doc_id"] == d2.doc_id

        # Full paragraph text returned on document detail (not truncated at 240 chars)
        detail = client.get(f"/api/v1/documents/{d1.doc_id}", headers=headers).json()
        assert len(detail["blocks"][0]["text"]) == len(long_para)

        # Widget deep_link normalizes 0.0.0.0 -> 127.0.0.1
        cards = client.get("/api/v1/widgets/cards", headers=headers).json()
        assert "http://127.0.0.1:7788" in cards[0]["deep_link"]
        assert "0.0.0.0" not in cards[0]["deep_link"]

        # PATCH /config hot-syncs in-memory services
        patch_res = client.patch(
            "/api/v1/config",
            json={"strong_default_model": "gpt-6.2-sol", "timezone": "UTC"},
            headers=headers,
        )
        assert patch_res.status_code == 200
        assert app.state.container.work_service.default_model == "gpt-6.2-sol"
        assert app.state.container.work_service.default_provider == "sudocode-gpt"
        assert app.state.container.chat_service.default_model == "gpt-6.2-sol"
        assert app.state.container.scheduler.timezone_name == "UTC"

        # I9: PUT /wiki/page rejects raw/ and works/ paths
        bad_put = client.put(
            "/api/v1/wiki/page",
            json={"path": "raw/evil.md", "body": "hacked"},
            headers=headers,
        )
        assert bad_put.status_code == 400
        bad_put2 = client.put(
            "/api/v1/wiki/page",
            json={"path": "works/evil.md", "body": "hacked"},
            headers=headers,
        )
        assert bad_put2.status_code == 400

        # I9: GET /wiki/page with no frontmatter id returns empty backlinks
        coord.save_wiki_page("wiki/topics/noid.md", {"title": "No ID"}, "Body\n", validate_refs=False)
        (coord.vault_dir / "wiki/topics/noid.md").write_text("---\ntitle: No ID\n---\n\nBody\n", encoding="utf-8")
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO page_links(from_rel_path, target_ref, target_doc_id, target_version, target_block_id, created_at) "
                "VALUES ('wiki/topics/other.md', 'doc_1@v1#p01', 'doc_1', 1, 'p01', '2026-12-02T00:00:00Z')"
            )
        page_res = client.get("/api/v1/wiki/page", params={"path": "wiki/topics/noid.md"}, headers=headers).json()
        assert page_res["backlinks"] == []
