from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from doraku.agent.pi_rpc import PiRpcEvent, PiSandboxPolicy
from doraku.api.app import create_app
from doraku.config import DorakuConfig, load_config
from doraku.ingest.plugins.base import FetchedContent, ItemRef, ListResult, SyncOutcome
from doraku.ingest.plugins.rss import upsert_rss_entries
from doraku.llm.cold_start import CurrentFocusOutput, PersonalCoreOutput, SelfMapExtract
from doraku.llm.focus_classifier import DocFocusMatch, FocusBatchClassifyOutput
from doraku.llm.proposals import ProposalCheckOutput
from doraku.llm.rating import RatingOutput
from doraku.llm.recommend import RecommendItemSignal, RecommendRankOutput
from doraku.llm.wiki_compiler import DocumentExtractOutput, TopicCompileOutput
from doraku.storage.markdown import dump_markdown
from doraku.storage.profile_cards import ProfileCard, save_profile_cards


class _FakePiFactory:
    def __call__(self, sandbox: PiSandboxPolicy):
        class _Client:
            async def start(self, provider: str, model: str) -> None:
                sandbox.staging_dir.mkdir(parents=True, exist_ok=True)

            async def prompt(self, text: str) -> AsyncIterator[PiRpcEvent]:
                yield PiRpcEvent(type="delta", payload={"delta": "ok"})
                yield PiRpcEvent(type="response", payload={"success": True})

            async def close(self) -> None:
                pass

        return _Client()


class _FakeLLMRouter:
    def __init__(self, *, fail_rating: bool = False) -> None:
        self.fail_rating = fail_rating
        self.extract_calls: list[str] = []
        self.focus_tag_calls: list[str] = []

    def resolve(self, model_alias: str) -> tuple[str, Any]:
        class _Ep:
            model_name = "fake-model"

        return model_alias, _Ep()

    async def complete_json(self, prompt: str, schema: Any, *, model_alias: str = "batch", **kwargs: Any) -> Any:
        if schema is SelfMapExtract:
            return SelfMapExtract(
                principles=["从终局倒推"],
                worldview_points=["AI 重构工具链"],
                key_quotes=[],
            )
        if schema is PersonalCoreOutput:
            return PersonalCoreOutput(
                methodology_md="# 个人方法论\n\n从终局倒推。\n",
                worldview_md="# 个人世界观\n\nAI 重构工具链。\n",
            )
        if schema is CurrentFocusOutput:
            return CurrentFocusOutput(
                focus_long_term=["AI 基础设施"],
                focus_current=["Agent 系统工程"],
                focus_occasional=[],
                focus_paused=[],
            )
        if schema is RatingOutput:
            if self.fail_rating:
                raise RuntimeError("simulated LLM outage")
            return RatingOutput(score=4, reason="高质量技术洞察")
        if schema is DocumentExtractOutput:
            self.extract_calls.append(prompt)
            return DocumentExtractOutput(
                topics=["ai-agents"],
                key_facts=["Agent 需要持久化检查点"],
                summary="讨论 Agent 检查点恢复架构",
            )
        if schema is FocusBatchClassifyOutput:
            self.focus_tag_calls.append(prompt)
            return FocusBatchClassifyOutput(matches=[])
        if schema is TopicCompileOutput:
            return TopicCompileOutput(title="AI Agents", body_md="# AI Agents\n\n- 核心进展。\n")
        if schema is RecommendRankOutput:
            return RecommendRankOutput(items=[])
        if schema is ProposalCheckOutput:
            return ProposalCheckOutput(material_change=False)
        raise AssertionError(f"Unexpected schema: {schema}")


def _build_app(tmp_path: Path, *, llm_router: Any | None = None):
    cfg = DorakuConfig(
        vault_dir=tmp_path / "vault",
        runtime_dir=tmp_path / "rt",
        owner_names=["方汉"],
    )
    app = create_app(
        cfg,
        llm_router=llm_router or _FakeLLMRouter(),
        pi_factory=_FakePiFactory(),
        enable_scheduler_loop=False,
        acquire_lock=False,
    )
    return app, cfg


def _auth_headers(tmp_path: Path) -> dict[str, str]:
    token = (tmp_path / "rt" / "state" / "session.token").read_text(encoding="utf-8").strip()
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_wizard_state_and_personal_dir_preview_and_import_api(tmp_path: Path):
    app, cfg = _build_app(tmp_path)
    personal_src = tmp_path / "my_personal_docs"
    (personal_src / "caifang").mkdir(parents=True)
    (personal_src / "speech").mkdir(parents=True)
    (personal_src / "think").mkdir(parents=True)
    (personal_src / "caifang" / "202601-访谈.md").write_text(
        "主持人：请问核心判断是什么？\n\n方汉：坚持从终局倒推，做长期正确的事情。\n",
        encoding="utf-8",
    )
    (personal_src / "speech" / "202602-演讲.md").write_text(
        "# 演讲正文\n\n工具链自动化是第一性原理。\n",
        encoding="utf-8",
    )
    (personal_src / "think" / "随笔.txt").write_text("个人思考笔记内容。\n", encoding="utf-8")

    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Fresh app -> wizard_completed=False, first_run=True
            wiz = await client.get("/api/v1/onboarding/wizard", headers=headers)
            assert wiz.status_code == 200
            wiz_data = wiz.json()
            assert wiz_data["wizard_completed"] is False
            assert wiz_data["first_run"] is True
            assert wiz_data["wizard_step"] == 1

            # Update wizard step
            upd = await client.post("/api/v1/onboarding/wizard/state", json={"wizard_step": 2}, headers=headers)
            assert upd.status_code == 200
            assert upd.json()["wizard_step"] == 2
            assert (await client.get("/api/v1/onboarding/wizard", headers=headers)).json()["wizard_step"] == 2

            # Preview invalid path -> 400
            bad_prev = await client.post(
                "/api/v1/onboarding/personal-dir/preview",
                json={"path": str(tmp_path / "does_not_exist")},
                headers=headers,
            )
            assert bad_prev.status_code == 400

            # Preview valid personal dir -> total & categories
            prev = await client.post(
                "/api/v1/onboarding/personal-dir/preview",
                json={"path": str(personal_src)},
                headers=headers,
            )
            assert prev.status_code == 200
            pdata = prev.json()
            assert pdata["total_files"] == 3
            assert pdata["categories"]["personal_interview"] == 1
            assert pdata["categories"]["personal_speech"] == 1
            assert pdata["categories"]["personal_note"] == 1
            assert len(pdata["preview"]) == 3

            # Import personal dir -> saves config WITHOUT mutating vault_dir
            orig_vault_dir = str(cfg.vault_dir)
            imp = await client.post(
                "/api/v1/onboarding/personal-dir/import",
                json={"path": str(personal_src), "owner_names": ["方汉", "Han"]},
                headers=headers,
            )
            assert imp.status_code == 200
            imp_data = imp.json()
            run_id = imp_data["run_id"]
            assert run_id

            # Wait for personal import + Stage A completion
            status = await app.state.container.pipeline.wait_for_run(run_id)
            http_status = await client.get(f"/api/v1/pipeline/status?run_id={run_id}", headers=headers)
            assert http_status.status_code == 200
            sdata = http_status.json()
            assert sdata["run_id"] == run_id
            stage_map = {s["stage"]: s for s in sdata["stages"]}
            assert stage_map["import_personal"]["status"] == "done"
            assert stage_map["draft_me_core"]["status"] == "done"
            assert status["status"] == "awaiting_media"

            # Verify vault_dir unchanged and config persisted
            assert str(app.state.container.cfg.vault_dir) == orig_vault_dir
            reloaded = load_config(cfg.runtime_dir)
            assert str(reloaded.vault_dir) == orig_vault_dir
            assert reloaded.personal_docs_dir == str(personal_src)
            assert reloaded.owner_names == ["方汉", "Han"]

            assert (cfg.vault_dir / "wiki" / "me" / "methodology.md").exists()
            assert (cfg.vault_dir / "wiki" / "me" / "worldview.md").exists()


@pytest.mark.asyncio
async def test_personal_dir_browser_upload_preserves_subdirs_and_blocks_traversal(tmp_path: Path):
    app, cfg = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Traversal attempts rejected with 400
            for bad_rel in ["../evil.md", "/abs/evil.md", "sub\\evil.md", "bad\x00.md", "", "a/../b.md"]:
                resp = await client.post(
                    "/api/v1/onboarding/personal-dir/upload",
                    files=[
                        ("files", ("good.md", b"hello", "text/markdown")),
                        ("files", ("bad.md", b"evil", "text/markdown")),
                    ],
                    data={
                        "relative_paths": ["think/good.md", bad_rel],
                        "owner_names": "方汉",
                    },
                    headers=headers,
                )
                assert resp.status_code == 400, f"Expected 400 for relative_path={bad_rel!r}, got {resp.status_code}"

            assert not (tmp_path / "evil.md").exists()
            staging_root = cfg.runtime_dir / "staging"
            assert not staging_root.exists() or list(staging_root.iterdir()) == []

            # Valid multipart upload preserves caifang/ & speech/ subdirs
            iv_bytes = "张涛：开场提问。\n\n方汉：这是本人核心观点。\n".encode("utf-8")
            sp_bytes = "# 大会主题演讲\n\n个人方法论总结。\n".encode("utf-8")
            ok = await client.post(
                "/api/v1/onboarding/personal-dir/upload",
                files=[
                    ("files", ("202601-访谈.md", iv_bytes, "text/markdown")),
                    ("files", ("202602-演讲.md", sp_bytes, "text/markdown")),
                ],
                data={
                    "relative_paths": ["caifang/202601-访谈.md", "speech/202602-演讲.md"],
                    "owner_names": "方汉",
                },
                headers=headers,
            )
            assert ok.status_code == 200
            odata = ok.json()
            run_id = odata["run_id"]
            assert Path(odata["staging_dir"]).is_relative_to(staging_root)

            await app.state.container.pipeline.wait_for_run(run_id)

            with app.state.container.db.connect() as conn:
                docs = conn.execute("SELECT id, title, source_type FROM documents ORDER BY title").fetchall()
                types = {r["source_type"] for r in docs}
                assert "personal_interview" in types
                assert "personal_speech" in types
                iv_doc = [r for r in docs if r["source_type"] == "personal_interview"][0]
                blocks = conn.execute(
                    "SELECT speaker_role, snippet FROM doc_blocks WHERE doc_id = ? ORDER BY start_line",
                    (iv_doc["id"],),
                ).fetchall()
                roles = {b["speaker_role"] for b in blocks}
                assert roles == {"interviewer", "self"}


@pytest.mark.asyncio
async def test_rss_sources_and_entries_click_fetches_and_ingests_on_demand_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    router = _FakeLLMRouter(fail_rating=True)
    app, _cfg = _build_app(tmp_path, llm_router=router)
    opml_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0"><body>
  <outline text="Tech" title="Tech">
    <outline type="rss" text="Engineering Blog" title="Engineering Blog" xmlUrl="https://example.com/feed.xml"/>
  </outline>
</body></opml>"""

    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            opml_resp = await client.post(
                "/api/v1/onboarding/opml",
                files={"file": ("rss.opml", opml_bytes, "application/xml")},
                headers=headers,
            )
            assert opml_resp.status_code == 200

            srcs_resp = await client.get("/api/v1/onboarding/rss-sources", headers=headers)
            assert srcs_resp.status_code == 200
            srcs_data = srcs_resp.json()
            assert srcs_data["total"] == 1
            src_id = srcs_data["items"][0]["id"]
            assert srcs_data["items"][0]["name"] == "Engineering Blog"

            # Seed 2 RSS entries in rss_entries (documents must still be 0!)
            upsert_rss_entries(
                app.state.container.db,
                [
                    ItemRef(
                        source_id=src_id,
                        external_id="ep-1",
                        title="Agent Checkpoints Deep Dive",
                        url="https://example.com/posts/agent-checkpoints",
                        author="Alice",
                        published_at="2026-12-01T10:00:00Z",
                        summary="Short summary",
                        metadata={"feed_name": "Engineering Blog"},
                    ),
                    ItemRef(
                        source_id=src_id,
                        external_id="ep-2",
                        title="Unrelated Note",
                        url="https://example.com/posts/other",
                        author="Bob",
                        published_at="2026-11-30T10:00:00Z",
                        summary="Other",
                        metadata={"feed_name": "Engineering Blog"},
                    ),
                ],
            )

            with app.state.container.db.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
                entry_rows = conn.execute("SELECT id, title FROM rss_entries ORDER BY published_at DESC").fetchall()
                target_entry_id = str(entry_rows[0]["id"])

            # Filterable GET /api/v1/rss/entries
            list_resp = await client.get(
                f"/api/v1/rss/entries?source_id={src_id}&q=Checkpoints&status=listed",
                headers=headers,
            )
            assert list_resp.status_code == 200
            ldata = list_resp.json()
            assert ldata["total"] == 1
            assert ldata["items"][0]["id"] == target_entry_id

            # Mock rss_plugin.fetch_item_content
            fetch_calls = 0

            async def _fake_fetch(item: ItemRef) -> FetchedContent:
                nonlocal fetch_calls
                fetch_calls += 1
                return FetchedContent(
                    outcome=SyncOutcome.SUCCESS,
                    title=item.title,
                    body="# Checkpoints\n\nParagraph one on durable pipelines.\n\nParagraph two.",
                    canonical_url=item.url,
                    author="Alice",
                    published_at="2026-12-01T10:00:00Z",
                )

            monkeypatch.setattr(app.state.container.rss_plugin, "fetch_item_content", _fake_fetch)

            save_profile_cards(
                app.state.container.coord,
                "focus",
                [ProfileCard(id="foc_test_1", title="Agent 系统工程", bucket="current_focus")],
            )

            # Hold crawl_lock to prove /open does NOT block on bulk crawl_lock!
            async with app.state.container.crawl_lock:
                r1 = await client.post(f"/api/v1/rss/entries/{target_entry_id}/open", headers=headers)
                assert r1.status_code == 200
                r2 = await client.post(f"/api/v1/rss/entries/{target_entry_id}/open", headers=headers)
                assert r2.status_code == 200
                await asyncio.sleep(0.05)

            d1, d2 = r1.json(), r2.json()
            assert fetch_calls == 1
            assert d1["id"] == d2["id"]
            assert d1["source_type"] == "rss"
            assert "durable pipelines" in d1["body"]
            assert len(d1["blocks"]) >= 1
            assert router.focus_tag_calls  # background focus tagging ran best-effort despite rating failure

            with app.state.container.db.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
                er = conn.execute(
                    "SELECT ingested_doc_id, status FROM rss_entries WHERE id = ?",
                    (target_entry_id,),
                ).fetchone()
                assert er["ingested_doc_id"] == d1["id"]
                assert er["status"] == "ingested"

            # 404 on unknown entry
            assert (await client.post("/api/v1/rss/entries/nonexistent/open", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_pipeline_start_resume_retry_and_health_running_jobs(tmp_path: Path):
    app, _cfg = _build_app(tmp_path)

    class _FakeBookmarkPlugin:
        plugin_id = "zhihu"
        display_name = "知乎"
        stage = "M2"

        def __init__(self) -> None:
            self.fail_bad = True

        async def diagnose(self) -> Any:
            from doraku.ingest.plugins.base import HealthReport

            return HealthReport(plugin_id="zhihu", status="ready", message="ok")

        async def list_new_items(self, cursor: str | None = None) -> ListResult:
            return ListResult(
                outcome=SyncOutcome.SUCCESS,
                items=[
                    ItemRef(
                        source_id="zhihu",
                        external_id="zh-ok",
                        title="Good Zhihu Post",
                        url="https://zhihu.com/p/1",
                        author="Author1",
                    ),
                    ItemRef(
                        source_id="zhihu",
                        external_id="zh-bad",
                        title="Flaky Zhihu Post",
                        url="https://zhihu.com/p/2",
                        author="Author2",
                    ),
                ],
                next_cursor="c2",
            )

        async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
            if item.external_id == "zh-bad" and self.fail_bad:
                return FetchedContent(
                    outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                    title=item.title,
                    canonical_url=item.url,
                    error="temporary 503",
                )
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=f"# {item.title}\n\nRich analysis content.",
                canonical_url=item.url,
                author=item.author,
            )

    fake_zhihu = _FakeBookmarkPlugin()

    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        app.state.container.registry.register_source(fake_zhihu, initial_status="ready", default_enabled=True)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Health before start: wizard_completed=False, running_jobs=0
            h0 = (await client.get("/api/v1/health", headers=headers)).json()
            assert h0["wizard_completed"] is False
            assert h0["running_jobs"] == 0

            # Hold crawl_lock briefly so we can verify idempotent start, 409 conflict, and /health running_jobs
            async with app.state.container.crawl_lock:
                r_start = await client.post(
                    "/api/v1/pipeline/start",
                    json={"sources": ["zhihu"], "mark_wizard_completed": True, "bookmark_max_per_source": 10},
                    headers=headers,
                )
                assert r_start.status_code == 200
                run_id = r_start.json()["run_id"]
                assert r_start.json()["wizard_completed"] is True

                # Idempotent same sources -> same run_id
                r_idem = await client.post(
                    "/api/v1/pipeline/start",
                    json={"sources": ["zhihu"]},
                    headers=headers,
                )
                assert r_idem.status_code == 200
                assert r_idem.json()["run_id"] == run_id

                # Different sources while active -> 409 Conflict
                r_conflict = await client.post(
                    "/api/v1/pipeline/start",
                    json={"sources": ["rss"]},
                    headers=headers,
                )
                assert r_conflict.status_code == 409

                # /health includes running pipeline_runs
                h1 = (await client.get("/api/v1/health", headers=headers)).json()
                assert h1["running_jobs"] >= 1
                assert h1["wizard_completed"] is True

            await app.state.container.pipeline.wait_for_run(run_id)

            # Check status shows completed_with_errors & failed zh-bad checkpoint
            st = await client.get(f"/api/v1/pipeline/status?run_id={run_id}", headers=headers)
            assert st.status_code == 200
            sdata = st.json()
            assert sdata["status"] == "completed_with_errors"
            assert sdata["crawl"]["done"] == 1
            assert sdata["crawl"]["failed"] == 1
            assert sdata["crawl"]["total"] == 2
            assert "zhihu" in sdata["crawl"]["by_source"]
            assert sdata["compile"]["total"] >= 2
            assert len(sdata["failed_items"]) == 1
            assert sdata["failed_items"][0]["item_key"] == "zhihu:zh-bad"

            # Invalid checkpoint retry -> 404
            assert (
                await client.post(
                    "/api/v1/pipeline/checkpoints/retry",
                    json={"run_id": run_id, "stage": "crawl_item", "item_key": "missing"},
                    headers=headers,
                )
            ).status_code == 404
            assert (
                await client.post(
                    "/api/v1/pipeline/checkpoints/retry",
                    json={"run_id": run_id, "stage": "bogus_stage", "item_key": "zhihu:zh-bad"},
                    headers=headers,
                )
            ).status_code == 404

            # Retry single failed checkpoint -> now succeeds and transitions run to completed
            fake_zhihu.fail_bad = False
            ret = await client.post(
                "/api/v1/pipeline/checkpoints/retry",
                json={"run_id": run_id, "stage": "crawl_item", "item_key": "zhihu:zh-bad"},
                headers=headers,
            )
            assert ret.status_code == 200
            rdata = ret.json()
            assert rdata["checkpoint"]["status"] == "done"
            assert rdata["run"]["status"] == "completed"

            # Unknown run_id on /pipeline/resume -> 404
            assert (
                await client.post(
                    "/api/v1/pipeline/resume",
                    json={"run_id": "run_missing"},
                    headers=headers,
                )
            ).status_code == 404

            # Simulate interrupted run and resume via /api/v1/pipeline/resume
            with app.state.container.db.connect() as conn:
                conn.execute("UPDATE pipeline_runs SET status = 'failed' WHERE id = ?", (run_id,))
                conn.execute(
                    "UPDATE pipeline_checkpoints SET status = 'failed' WHERE run_id = ? AND stage = 'digest'",
                    (run_id,),
                )

            res = await client.post(
                "/api/v1/pipeline/resume",
                json={"run_id": run_id, "retry_failed": True},
                headers=headers,
            )
            assert res.status_code == 200
            assert res.json()["run_id"] == run_id
            resumed_status = await app.state.container.pipeline.wait_for_run(run_id)
            assert resumed_status["status"] == "completed"


@pytest.mark.asyncio
async def test_rss_open_concurrent_double_click_single_flight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from doraku.api.routers import feed as feed_router

    app, _cfg = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        upsert_rss_entries(
            app.state.container.db,
            [
                ItemRef(
                    source_id="src_1",
                    external_id="dup-1",
                    title="Concurrent Click Article",
                    url="https://example.com/posts/concurrent",
                    author="Alice",
                    published_at="2026-12-02T10:00:00Z",
                    summary="Summary",
                    metadata={"feed_name": "Tech Feed"},
                ),
            ],
        )
        with app.state.container.db.connect() as conn:
            entry_id = str(conn.execute("SELECT id FROM rss_entries LIMIT 1").fetchone()["id"])

        fetch_calls = 0

        async def _slow_fetch(item: ItemRef) -> FetchedContent:
            nonlocal fetch_calls
            fetch_calls += 1
            await asyncio.sleep(0.05)
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body="# Concurrent Article\n\nSingle-flight body paragraph.",
                canonical_url=item.url,
                author=item.author,
                published_at=item.published_at,
            )

        monkeypatch.setattr(app.state.container.rss_plugin, "fetch_item_content", _slow_fetch)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1, r2 = await asyncio.gather(
                client.post(f"/api/v1/rss/entries/{entry_id}/open", headers=headers),
                client.post(f"/api/v1/rss/entries/{entry_id}/open", headers=headers),
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            d1, d2 = r1.json(), r2.json()
            assert d1["id"] == d2["id"]
            assert fetch_calls == 1
            await asyncio.sleep(0.05)

        with app.state.container.db.connect() as conn:
            docs = conn.execute("SELECT id, current_version FROM documents").fetchall()
            assert len(docs) == 1
            assert int(docs[0]["current_version"]) == 1
        assert feed_router._RSS_OPEN_LOCKS == {}


@pytest.mark.asyncio
async def test_personal_dir_upload_failure_cleans_staging_and_preserves_owner_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app, cfg = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        assert app.state.container.cfg.owner_names == ["方汉"]
        staging_root = cfg.runtime_dir / "staging"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Case 1: Only unsupported .exe files uploaded -> HTTP 400, staging cleaned, owner_names untouched
            r_exe = await client.post(
                "/api/v1/onboarding/personal-dir/upload",
                files=[("files", ("installer.exe", b"MZ...", "application/octet-stream"))],
                data={"relative_paths": ["bin/installer.exe"], "owner_names": "新用户名"},
                headers=headers,
            )
            assert r_exe.status_code == 400
            assert not staging_root.exists() or list(staging_root.iterdir()) == []
            assert app.state.container.cfg.owner_names == ["方汉"]

            # Case 2: Valid file uploaded, but start_personal_import raises ValueError -> HTTP 400, staging cleaned, owner_names untouched
            def _boom(*args: Any, **kwargs: Any) -> str:
                raise ValueError("simulated pipeline start failure")

            monkeypatch.setattr(app.state.container.pipeline, "start_personal_import", _boom)
            r_fail = await client.post(
                "/api/v1/onboarding/personal-dir/upload",
                files=[("files", ("note.md", b"# Note\n\nContent.", "text/markdown"))],
                data={"relative_paths": ["think/note.md"], "owner_names": "新用户名"},
                headers=headers,
            )
            assert r_fail.status_code == 400
            assert not staging_root.exists() or list(staging_root.iterdir()) == []
            assert app.state.container.cfg.owner_names == ["方汉"]
            if (cfg.runtime_dir / "config.yaml").exists():
                reloaded = load_config(cfg.runtime_dir)
                assert reloaded.owner_names == ["方汉"]


@pytest.mark.asyncio
async def test_personal_dir_upload_parses_fullwidth_semicolon_and_rejects_concurrent_409(tmp_path: Path):
    app, cfg = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/onboarding/personal-dir/upload",
                files=[("files", ("note.md", b"# Note\n\nContent.", "text/markdown"))],
                data={"relative_paths": ["think/note.md"], "owner_names": "方汉；Han"},
                headers=headers,
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["owner_names"] == ["方汉", "Han"]
            assert app.state.container.cfg.owner_names == ["方汉", "Han"]
            assert load_config(cfg.runtime_dir).owner_names == ["方汉", "Han"]
            await app.state.container.pipeline.wait_for_run(data["run_id"])

            # Simulate an active personal import task -> both /upload and /import must return 409
            gate = asyncio.Event()
            busy_task = asyncio.create_task(gate.wait())
            app.state.container.pipeline._personal_tasks["run_busy"] = busy_task
            staging_root = cfg.runtime_dir / "staging"
            try:
                r_up_409 = await client.post(
                    "/api/v1/onboarding/personal-dir/upload",
                    files=[("files", ("note2.md", b"# Note2\n\nContent.", "text/markdown"))],
                    data={"relative_paths": ["think/note2.md"], "owner_names": "方汉"},
                    headers=headers,
                )
                assert r_up_409.status_code == 409
                assert list(staging_root.iterdir()) == [Path(data["staging_dir"])]

                personal_dir = tmp_path / "pdir_busy"
                (personal_dir / "think").mkdir(parents=True)
                (personal_dir / "think" / "a.md").write_text("hi", encoding="utf-8")
                r_imp_409 = await client.post(
                    "/api/v1/onboarding/personal-dir/import",
                    json={"path": str(personal_dir), "owner_names": ["方汉"]},
                    headers=headers,
                )
                assert r_imp_409.status_code == 409
            finally:
                gate.set()
                await busy_task
                app.state.container.pipeline._personal_tasks.pop("run_busy", None)

            # Resuming an already completed run_id returns actual status ("completed") instead of "running"
            completed_id = data["run_id"]
            with app.state.container.db.connect() as conn:
                conn.execute("UPDATE pipeline_runs SET status = 'completed' WHERE id = ?", (completed_id,))
            res_done = await client.post(
                "/api/v1/pipeline/resume",
                json={"run_id": completed_id, "retry_failed": True},
                headers=headers,
            )
            assert res_done.status_code == 200
            assert res_done.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_cookie_upload_auto_enables_authed_platforms_and_rss_always_default(tmp_path: Path):
    app, _ = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        headers = _auth_headers(tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Even if rss was somehow toggled disabled in DB, default pipeline start still includes rss
            assert (
                await client.patch("/api/v1/plugins/rss", json={"enabled": False}, headers=headers)
            ).status_code == 200
            r_start = await client.post("/api/v1/pipeline/start", json={}, headers=headers)
            assert r_start.status_code == 200
            assert "rss" in r_start.json()["sources"]
            await app.state.container.pipeline.wait_for_run(r_start.json()["run_id"])

            # Uploading cookies.txt auto-enables authenticated platforms (zhihu, x)
            cookie_bytes = (
                "# Netscape HTTP Cookie File\n"
                ".zhihu.com\tTRUE\t/\tTRUE\t2147483647\tz_c0\tSECRET_ZHIHU\n"
                ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tSECRET_X_AUTH\n"
                ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tSECRET_X_CT0\n"
            ).encode("utf-8")
            up = await client.post(
                "/api/v1/credentials/cookies/upload",
                files={"file": ("cookies.txt", cookie_bytes, "text/plain")},
                headers=headers,
            )
            assert up.status_code == 200
            plugins = (await client.get("/api/v1/plugins", headers=headers)).json()
            pmap = {p["id"]: p for p in plugins}
            assert pmap["zhihu"]["enabled"] is True
            assert pmap["x"]["enabled"] is True
            assert pmap["weibo"]["enabled"] is False
