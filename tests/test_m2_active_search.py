from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from doraku.ingest.plugins.base import SyncOutcome
from doraku.ingest.search import ActiveSearchPlugin, run_active_search
from doraku.llm.search_queries import SearchQueryPlan, generate_active_search_queries
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database


def _setup_vault(tmp_path: Path):
    vault = tmp_path / "vault"
    runtime = tmp_path / "runtime"
    db = Database(runtime / "state" / "doraku.db")
    db.init_schema()
    coord = StorageCoordinator(vault, runtime, db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(runtime / "logs", mirror_stdout=False)

    coord.save_wiki_page(
        "wiki/me/focus.md",
        {"id": "me_focus", "title": "当前关注", "status": "confirmed"},
        "## 当前重点\n- Agent harness architecture\n- AI dubbing lip-sync latency\n",
        validate_refs=False,
    )
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at)
            VALUES ('vp_1', 'AI配音短剧成本口径', 1, 'active', '[]', 'wiki/me/viewpoints/vp_1.md', '2026-12-01', '2026-12-01')
            """
        )
        conn.execute(
            """
            INSERT INTO viewpoint_versions(viewpoint_id, version, statement, conditions, effective_from, evidence_refs_json, created_at)
            VALUES ('vp_1', 1, 'AI配音可降低多语言短剧交付成本50%', '单人旁白剧集', '2026-05-01', '[]', '2026-12-01')
            """
        )
        conn.execute(
            """
            INSERT INTO predictions(id, title, statement, metrics, conditions, deadline, resolution_rule, confidence, review_status, rel_path, created_at, updated_at)
            VALUES ('pred_1', '开源推理价格预测', '开源大模型每百万Token成本将在2026年底跌破0.1美元', '$/1M tokens', '公开API定价', '2026-12-31', '对比主流API价目表', 0.7, 'pending', 'wiki/me/predictions/pred_1.md', '2026-12-01', '2026-12-01')
            """
        )
    return db, coord, logger


async def test_generate_active_search_queries_includes_counter_evidence_and_predictions(tmp_path: Path):
    _, coord, _ = _setup_vault(tmp_path)

    class FakeRouter:
        async def complete_json(self, prompt: str, schema_model: type[Any], **kwargs: Any) -> Any:
            assert "AI配音" in prompt
            assert "开源推理价格预测" in prompt
            return schema_model.model_validate(
                {
                    "queries": [
                        {
                            "platform": "github",
                            "query": "agent harness benchmark",
                            "intent": "explore",
                            "target_ref": "focus:Agent harness architecture",
                            "rationale": "Track new open-source agent harnesses",
                        },
                        {
                            "platform": "arxiv",
                            "query": "AI dubbing lip sync failure cases rework cost",
                            "intent": "counter_evidence",
                            "target_ref": "vp_1",
                            "rationale": "Search counter-evidence and failure modes against vp_1",
                        },
                        {
                            "platform": "x",
                            "query": "open weights LLM inference token pricing 2026",
                            "intent": "prediction_check",
                            "target_ref": "pred_1",
                            "rationale": "Monitor pricing benchmarks for pred_1",
                        },
                    ]
                }
            )

    plans = await generate_active_search_queries(coord, FakeRouter())
    assert len(plans) == 3
    assert {p.platform for p in plans} == {"github", "arxiv", "x"}
    assert any(p.intent in {"counter_evidence", "failure_case"} and p.target_ref == "vp_1" for p in plans)
    assert any(p.intent == "prediction_check" and p.target_ref == "pred_1" for p in plans)

    # Also test deterministic fallback when LLM fails
    class BrokenRouter:
        async def complete_json(self, prompt: str, schema_model: type[Any], **kwargs: Any) -> Any:
            raise RuntimeError("offline")

    fb_plans = await generate_active_search_queries(coord, BrokenRouter())
    assert len(fb_plans) >= 2
    assert any(p.intent == "counter_evidence" for p in fb_plans)
    assert any(p.intent == "prediction_check" for p in fb_plans)


async def test_arxiv_atom_search_and_github_agent_reach_parsing(tmp_path: Path):
    _, _, logger = _setup_vault(tmp_path)

    arxiv_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2612.00123v1</id>
        <updated>2026-12-01T00:00:00Z</updated>
        <published>2026-12-01T00:00:00Z</published>
        <title>Reliable Agent Harness Checkpoints</title>
        <summary>We measure failure recovery across long-horizon coding agents.</summary>
        <author><name>Jane Researcher</name></author>
        <link title="pdf" href="https://arxiv.org/pdf/2612.00123v1.pdf" rel="related" type="application/pdf"/>
      </entry>
    </feed>
    """

    def handler(req: httpx.Request) -> httpx.Response:
        if "export.arxiv.org" in str(req.url):
            return httpx.Response(200, text=arxiv_xml)
        return httpx.Response(404)

    class FakeAgentReach:
        async def run(self, channel: str, action: str, args: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
            if channel == "github" and action == "search":
                return {
                    "ok": True,
                    "items": [
                        {
                            "title": "org/agent-harness",
                            "url": "https://github.com/org/agent-harness",
                            "author": "org",
                            "published_at": "2026-11-28T10:00:00Z",
                            "text": "Minimal reproducible agent harness",
                            "raw": {"stargazers_count": 420},
                        }
                    ],
                }
            if channel == "github" and action == "read":
                return {
                    "ok": True,
                    "items": [
                        {
                            "title": "org/agent-harness",
                            "url": "https://github.com/org/agent-harness",
                            "author": "org",
                            "text": "# Agent Harness\n\nFull README with benchmark table and failure cases.",
                        }
                    ],
                }
            return {"ok": False}

    plugin = ActiveSearchPlugin(
        FakeAgentReach(),  # type: ignore[arg-type]
        logger,
        http_transport=httpx.MockTransport(handler),
    )

    arxiv_res = await plugin.search_arxiv("agent harness", limit=3)
    assert arxiv_res.outcome == SyncOutcome.SUCCESS
    assert len(arxiv_res.items) == 1
    assert arxiv_res.items[0].author == "Jane Researcher"
    assert "2612.00123" in arxiv_res.items[0].url
    fetched_arxiv = await plugin.fetch_item_content(arxiv_res.items[0])
    assert "failure recovery" in fetched_arxiv.body
    assert "2612.00123v1.pdf" in fetched_arxiv.body

    gh_res = await plugin.search_github("agent harness", limit=3)
    assert gh_res.outcome == SyncOutcome.SUCCESS
    assert len(gh_res.items) == 1
    fetched_gh = await plugin.fetch_item_content(gh_res.items[0])
    assert "Full README with benchmark table" in fetched_gh.body


async def test_active_search_isolates_x_failure_from_github_and_arxiv(tmp_path: Path):
    db, coord, logger = _setup_vault(tmp_path)

    arxiv_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2612.09999v1</id>
        <published>2026-12-01T00:00:00Z</published>
        <title>Dubbing Rework Study</title>
        <summary>Empirical cost of multi-speaker lip-sync rework in short dramas.</summary>
        <author><name>A. Author</name></author>
      </entry>
    </feed>
    """

    class PartialAgentReach:
        async def run(self, channel: str, action: str, args: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
            if channel == "twitter":
                raise RuntimeError("twitter login required: not logged in")
            if channel == "github" and action == "search":
                return {
                    "ok": True,
                    "items": [
                        {
                            "title": "lab/dubbing-eval",
                            "url": "https://github.com/lab/dubbing-eval",
                            "author": "lab",
                            "text": "Evaluation suite for dubbing latency",
                        }
                    ],
                }
            if channel == "github" and action == "read":
                return {
                    "ok": True,
                    "items": [{"title": "lab/dubbing-eval", "url": "https://github.com/lab/dubbing-eval", "text": "Detailed benchmark results."}],
                }
            return {"ok": False}

    plugin = ActiveSearchPlugin(
        PartialAgentReach(),  # type: ignore[arg-type]
        logger,
        http_transport=httpx.MockTransport(lambda req: httpx.Response(200, text=arxiv_xml)),
    )

    custom_plans = [
        SearchQueryPlan(platform="github", query="dubbing eval", intent="replication", target_ref="vp_1"),
        SearchQueryPlan(platform="arxiv", query="dubbing rework", intent="counter_evidence", target_ref="vp_1"),
        SearchQueryPlan(platform="x", query="dubbing cost", intent="counter_evidence", target_ref="vp_1"),
    ]

    summary = await run_active_search(coord, None, plugin, custom_queries=custom_plans, rate_new=False)
    assert summary["ingested"] == 2
    assert summary["platform_status"]["github"] == "success"
    assert summary["platform_status"]["arxiv"] == "success"
    assert summary["platform_status"]["x"] in {"auth_expired", "dependency_missing", "error"}

    # Running a second time deduplicates cleanly
    summary2 = await run_active_search(coord, None, plugin, custom_queries=custom_plans, rate_new=False)
    assert summary2["deduplicated"] == 2
    with db.connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        assert count == 2
        channels = {r["channel"] for r in conn.execute("SELECT channel FROM discoveries").fetchall()}
        assert {"search_github", "search_arxiv"}.issubset(channels)
