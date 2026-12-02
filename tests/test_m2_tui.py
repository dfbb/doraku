from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from doraku.agent.pi_rpc import PiRpcEvent
from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.ingest.dedup import ingest_document
from doraku.storage.markdown import new_id
from doraku.tui.app import DorakuTuiApp
from doraku.tui.client import DorakuHttpClient, resolve_tui_token


class _FakeTuiPiClient:
    def __init__(self, sandbox: Any, cite_doc_id: str) -> None:
        self.sandbox = sandbox
        self.cite_doc_id = cite_doc_id
        self.closed = False

    async def start(self, provider: str, model: str) -> None:
        return None

    async def prompt(self, message: str):
        if "Skill" in message or "source.md" in message or "blog" in message.lower():
            (self.sandbox.staging_dir / "source.md").write_text(
                f"# TUI Blog Work\n\nEvidence [[{self.cite_doc_id}@v1#p01]].\n",
                encoding="utf-8",
            )
            (self.sandbox.staging_dir / "speaker_notes.md").write_text("Notes.\n", encoding="utf-8")
            yield PiRpcEvent(type="delta", payload={"delta": "Generated TUI work draft."})
            yield PiRpcEvent(type="done", payload={})
            return
        yield PiRpcEvent(type="delta", payload={"delta": f"TUI Pi reply to: {message[-40:]}"})
        yield PiRpcEvent(type="done", payload={})

    async def close(self) -> None:
        self.closed = True


class _FakeTuiPiFactory:
    def __init__(self) -> None:
        self.cite_doc_id = ""

    def __call__(self, sandbox: Any) -> _FakeTuiPiClient:
        return _FakeTuiPiClient(sandbox, self.cite_doc_id)


def test_tui_client_reads_session_token_from_state_dir(tmp_path: Path):
    rt = tmp_path / "rt"
    (rt / "state").mkdir(parents=True)
    (rt / "state" / "session.token").write_text("tok_from_file_123\n", encoding="utf-8")
    assert resolve_tui_token(rt, None) == "tok_from_file_123"
    assert resolve_tui_token(rt, "explicit_tok") == "explicit_tok"


async def test_tui_end_to_end_flows_share_daemon_state(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    factory = _FakeTuiPiFactory()
    app = create_app(cfg, pi_factory=factory, enable_scheduler_loop=False, acquire_lock=False)

    async with app.router.lifespan_context(app):
        container = app.state.container
        token = container.session_token

        # Seed a document, daily recommendation, pending proposal, and a structured log entry
        ing = ingest_document(
            container.coord,
            title="反对观点的深度实测报告",
            body="# 反对观点的深度实测报告\n\n多人对白短剧返工工时吞噬了AI配音红利。\n",
            source_type="web",
            channel="rss",
            origin_ref="https://example.com/rework",
            canonical_url="https://example.com/rework",
        )
        factory.cite_doc_id = ing.doc_id
        from doraku.config import local_today

        today = local_today(cfg.timezone).isoformat()
        with container.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_recommendations(rec_date, doc_id, rank_order, score, reason, created_at)
                VALUES (?, ?, 1, 0.92, '首个拆解返工工时的实测报告', '2026-12-02T00:00:00Z')
                """,
                (today, ing.doc_id),
            )
            prop_id = new_id("prop_")
            conn.execute(
                """
                INSERT INTO proposals(
                    id, title, proposal_type, status, target_id, old_statement, proposed_statement,
                    evidence_refs_json, applied_methods_json, model_inference_steps, strongest_counter,
                    scope_conditions, verification_plan, rel_path, created_at, updated_at
                ) VALUES (?, ?, 'new_viewpoint', 'pending', '', '', ?, ?, '[]', 'step', 'counter', '多人对白', 'verify', ?, '2026-12-02', '2026-12-02')
                """,
                (
                    prop_id,
                    "AI配音成本口径",
                    "按验收成片分钟成本评估AI配音",
                    f'["{ing.doc_id}@v1#p01"]',
                    f"wiki/proposals/{prop_id}.md",
                ),
            )
        container.coord.save_wiki_page(
            f"wiki/proposals/{prop_id}.md",
            {"id": prop_id, "title": "AI配音成本口径", "status": "pending", "proposal_type": "new_viewpoint"},
            "按验收成片分钟成本评估AI配音\n",
            validate_refs=False,
        )
        container.logger.log("ERROR", "ingest.bookmarks.zhihu", "simulated auth failure", job_id="job_tui_99")

        transport = httpx.ASGITransport(app=app)
        client = DorakuHttpClient("http://testserver", token=token, transport=transport)
        tui_app = DorakuTuiApp(client)

        async with tui_app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            # 1. Reading tab: verify feed loaded, apply 5-star rating and disagree stance
            assert len(tui_app.feed_items) == 1
            await tui_app.rate_selected_doc(5)
            await tui_app.set_selected_stance("disagree")
            doc_resp = await client.get_document(ing.doc_id)
            assert doc_resp["rating"]["manual_score"] == 5
            assert doc_resp["rating"]["display_score"] == 5
            assert doc_resp["rating"]["stance"] == "disagree"

            # 2. Search tab: query FTS5
            hits = await tui_app.run_search("返工工时", scope="all")
            assert any(h["doc_id"] == ing.doc_id for h in hits)

            # 3. Proposals tab: approve proposal -> creates viewpoint visible to daemon API
            approved = await tui_app.act_on_selected_proposal("approve")
            assert approved is not None
            assert approved["status"] == "approved"
            props_after = await client.list_proposals()
            assert any(p["id"] == prop_id and p["status"] == "approved" for p in props_after)

            # 4. Chat & Skills tab: create shared chat session + send SSE message + generate work
            sess = await tui_app.create_chat_session("TUI 深度讨论")
            reply = await tui_app.send_chat_message("总结返工成本证据")
            assert "TUI Pi reply" in reply
            sessions_api = await client.list_chat_sessions()
            assert any(s["id"] == sess["id"] for s in sessions_api)

            work = await tui_app.run_skill_work(
                skill_id="viewpoint-blog",
                title="TUI Blog Work",
                work_type="blog",
                audience="研发负责人",
            )
            assert work.get("work_id", "").startswith("work_")

            # 5. Logs tab: filter by level=ERROR and job_id=job_tui_99
            logs = await tui_app.load_logs(level="ERROR", job_id="job_tui_99")
            assert len(logs) == 1
            assert logs[0]["job_id"] == "job_tui_99"
        await client.aclose()
