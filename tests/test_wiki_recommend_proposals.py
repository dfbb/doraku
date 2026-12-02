from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from doraku.ingest.dedup import ingest_document
from doraku.llm.proposals import (
    ProposalCheckOutput,
    apply_proposal_action,
    edit_viewpoint_directly,
    generate_proposals_for_documents,
    list_due_predictions,
    review_prediction,
)
from doraku.llm.rating import set_manual_rating
from doraku.llm.recommend import build_today_recommendations
from doraku.llm.wiki_compiler import compile_documents_incrementally
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file


def make_seeded_coord(
    tmp_path: Path,
    *,
    domain_a_count: int = 4,
    shared_cluster_count: int = 2,
    domain_b_count: int = 2,
) -> StorageCoordinator:
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    coord.save_wiki_page(
        "wiki/me/focus.md",
        {
            "id": "me_focus",
            "title": "关注焦点",
            "status": "confirmed",
            "buckets": {
                "long_term": ["domain_a"],
                "current_focus": ["domain_a", "domain_b"],
                "occasional": [],
                "paused": [],
            },
        },
        "# 关注焦点\n\n- domain_a\n- domain_b\n",
        validate_refs=False,
    )
    now = datetime.now(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO evidence_clusters(id, title, summary, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("cl_shared", "共同实验事件", "两篇报导引用同一实验", now, now),
        )

    for i in range(domain_a_count):
        res = ingest_document(
            coord,
            title=f"domain_a 文章 {i}",
            body=f"关于 domain_a 的实测内容 {i}",
            source_type="rss",
            channel="rss",
            origin_ref=f"feed_a_{i}",
        )
        set_manual_rating(coord, res.doc_id, 5 if i < shared_cluster_count else 4)
        if i < shared_cluster_count:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE documents SET evidence_cluster_id = ? WHERE id = ?",
                    ("cl_shared", res.doc_id),
                )

    for i in range(domain_b_count):
        res = ingest_document(
            coord,
            title=f"domain_b 文章 {i}",
            body=f"关于 domain_b 的一手数据 {i}",
            source_type="rss",
            channel="rss",
            origin_ref=f"feed_b_{i}",
        )
        set_manual_rating(coord, res.doc_id, 4)

    return coord


class FakeRecommendRouter:
    async def complete_json(
        self,
        prompt: str,
        schema_model: type[BaseModel],
        *,
        model_alias: str = "batch",
        system: str = "",
        max_tokens: int = 8192,
    ) -> BaseModel:
        items = []
        for line in prompt.splitlines():
            if line.startswith("- doc_"):
                parts = [p.strip() for p in line[2:].split("|")]
                doc_id = parts[0]
                title = parts[1] if len(parts) > 1 else ""
                topic = "domain_a" if "domain_a" in title else "domain_b"
                items.append(
                    {
                        "doc_id": doc_id,
                        "topic": topic,
                        "focus_relevance": 0.9 if topic == "domain_a" else 0.85,
                        "novelty": 0.8,
                        "why_read_today": f"包含 {topic} 核心新增证据，值得今日精读。",
                    }
                )
        return schema_model.model_validate({"items": items})


class CountingCompilerRouter:
    def __init__(self, doc_id: str) -> None:
        self.doc_id = doc_id
        self.extract_calls = 0
        self.compile_calls = 0

    def resolve_endpoint(self, model_alias: str):
        class _Ep:
            llm_model = "fake-batch"
        return _Ep()

    async def complete_json(
        self,
        prompt: str,
        schema_model: type[BaseModel],
        *,
        model_alias: str = "batch",
        system: str = "",
        max_tokens: int = 8192,
    ) -> BaseModel:
        if schema_model.__name__ == "DocumentExtractOutput":
            self.extract_calls += 1
            return schema_model.model_validate(
                {
                    "topics": ["ai_dubbing"],
                    "key_facts": [f"AI 配音返工成本高 [[{self.doc_id}@v1#p01]]"],
                    "summary": "多语言配音实测总结",
                }
            )
        self.compile_calls += 1
        return schema_model.model_validate(
            {
                "title": "AI 配音专题",
                "body_md": f"# AI 配音专题\n\n核心发现见 [[{self.doc_id}@v1#p01]]。\n",
            }
        )


def make_wiki_fixture(tmp_path: Path) -> tuple[StorageCoordinator, str, Path]:
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    untouched = coord.save_wiki_page(
        "wiki/topics/untouched_topic.md",
        {"id": "topic_untouched", "title": "无关专题"},
        "# 无关专题\n\n保持原样。\n",
        validate_refs=False,
    )
    res = ingest_document(
        coord,
        title="AI配音返工日志",
        body="多人抢话场景下，口型返工吞噬了推理降价红利。",
        source_type="rss",
        channel="rss",
        origin_ref="f_dub",
    )
    return coord, res.doc_id, untouched


def make_proposal_fixture(tmp_path: Path) -> tuple[StorageCoordinator, str, str]:
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    ev = ingest_document(
        coord,
        title="制作日志",
        body="多人抢话场景返工工时翻倍。",
        source_type="rss",
        channel="rss",
        origin_ref="log1",
    )
    vp_id = "vp_cost_metric"
    now = datetime.now(timezone.utc).isoformat()
    vp_fm: dict[str, Any] = {
        "id": vp_id,
        "title": "AI配音短剧的成本评估口径",
        "current_version": 1,
        "status": "active",
        "topic_ids": ["ai_dubbing"],
        "updated_at": now,
        "versions": [
            {
                "version": 1,
                "statement": "AI配音已将多语言短剧交付成本降低50%以上",
                "conditions": "单人旁白或低口型要求剧集",
                "effective_from": "2026-05-01",
                "trigger_proposal_id": None,
                "evidence_refs": [f"{ev.doc_id}@v1#p01"],
            }
        ],
    }
    coord.save_wiki_page(
        f"wiki/me/viewpoints/{vp_id}.md",
        vp_fm,
        f"# AI配音短剧的成本评估口径\n\n## v1\nAI配音降低成本 [[{ev.doc_id}@v1#p01]]。\n",
        validate_refs=True,
    )
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at)
            VALUES (?, ?, 1, 'active', '["ai_dubbing"]', ?, ?, ?)
            """,
            (vp_id, vp_fm["title"], f"wiki/me/viewpoints/{vp_id}.md", now, now),
        )
        conn.execute(
            """
            INSERT INTO viewpoint_versions(
                viewpoint_id, version, statement, conditions, effective_from,
                revision_reason, evidence_refs_json, created_at
            ) VALUES (?, 1, ?, ?, '2026-05-01', '', '[]', ?)
            """,
            (vp_id, vp_fm["versions"][0]["statement"], vp_fm["versions"][0]["conditions"], now),
        )

    prop_id = "prop_rev_1"
    prop_rel = f"wiki/proposals/{prop_id}.md"
    coord.save_wiki_page(
        prop_rel,
        {
            "id": prop_id,
            "proposal_type": "revise_viewpoint",
            "status": "pending",
            "target_id": vp_id,
            "title": "修订AI配音成本口径",
            "old_statement": vp_fm["versions"][0]["statement"],
            "proposed_statement": "按成片验收总成本评价AI配音",
            "evidence_refs": [f"{ev.doc_id}@v1#p01"],
            "scope_conditions": "多人抢话剧集",
        },
        f"建议修订，证据见 [[{ev.doc_id}@v1#p01]]。\n",
        validate_refs=True,
    )
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO proposals(
                id, proposal_type, status, target_id, title, old_statement, proposed_statement,
                evidence_refs_json, scope_conditions, rel_path, created_at, updated_at
            ) VALUES (?, 'revise_viewpoint', 'pending', ?, '修订AI配音成本口径', ?, ?, ?, '多人抢话剧集', ?, ?, ?)
            """,
            (
                prop_id,
                vp_id,
                vp_fm["versions"][0]["statement"],
                "按成片验收总成本评价AI配音",
                f'["{ev.doc_id}@v1#p01"]',
                prop_rel,
                now,
                now,
            ),
        )
    return coord, vp_id, prop_id


@pytest.mark.asyncio
async def test_recommendations_cluster_same_event_and_respect_domain_quota(tmp_path: Path):
    coord = make_seeded_coord(tmp_path, domain_a_count=4, shared_cluster_count=2, domain_b_count=2)
    recs = await build_today_recommendations(coord, FakeRecommendRouter(), limit=5, max_per_topic=2)
    cluster_cards = [r for r in recs if r["related_docs"]]
    assert len(cluster_cards) == 1
    assert sum(1 for r in recs if r["topic"] == "domain_a") <= 2
    assert any(r["topic"] == "domain_b" for r in recs)
    assert all(r["why_read_today"] for r in recs)


@pytest.mark.asyncio
async def test_incremental_compiler_reuses_extraction_snapshot_and_updates_only_affected_topic(tmp_path: Path):
    coord, doc_id, untouched_topic = make_wiki_fixture(tmp_path)
    router = CountingCompilerRouter(doc_id)
    mtime_before = untouched_topic.stat().st_mtime_ns
    r1 = await compile_documents_incrementally(coord, router, [doc_id])
    assert r1["extracted"] == 1 and r1["reused"] == 0
    calls_after_first = router.extract_calls
    r2 = await compile_documents_incrementally(coord, router, [doc_id])
    assert r2["reused"] == 1
    assert router.extract_calls == calls_after_first
    assert untouched_topic.stat().st_mtime_ns == mtime_before


@pytest.mark.asyncio
async def test_proposal_edit_approve_creates_v2_and_preserves_v1_and_zero_proposal_gate(tmp_path: Path):
    coord, vp_id, prop_id = make_proposal_fixture(tmp_path)
    res = apply_proposal_action(
        coord,
        prop_id,
        action="edit_approve",
        edited_statement="按每分钟验收成片总成本评价",
        edited_conditions="多人抢话且口型对齐剧集",
        revision_reason="返工工时数据",
    )
    assert res["version"] == 2
    vp = parse_markdown_file(tmp_path / f"vault/wiki/me/viewpoints/{vp_id}.md")
    assert vp.frontmatter["current_version"] == 2 and len(vp.frontmatter["versions"]) == 2
    assert vp.frontmatter["versions"][0]["version"] == 1

    direct = edit_viewpoint_directly(
        coord,
        vp_id,
        new_statement="手工微调",
        new_conditions="同上",
        revision_reason="措辞精简",
    )
    assert direct["version"] == 3

    # Zero-proposal gate: material_change=False produces 0 proposals
    class NoChangeRouter:
        async def complete_json(self, prompt, schema_model, **kwargs):
            return ProposalCheckOutput(material_change=False)

    created = await generate_proposals_for_documents(coord, NoChangeRouter(), [])
    assert created == []

    # Prediction due scan & review
    now = datetime.now(timezone.utc).isoformat()
    pred_id = "pred_1"
    pred_rel = f"wiki/me/predictions/{pred_id}.md"
    coord.save_wiki_page(
        pred_rel,
        {
            "id": pred_id,
            "title": "2026年底推理降价",
            "confidence": 0.75,
            "deadline": "2026-12-01",
            "review_status": "pending",
        },
        "预测内容。\n",
        validate_refs=False,
    )
    with coord.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO predictions(
                id, title, statement, confidence, deadline, review_status, rel_path, created_at, updated_at
            ) VALUES (?, '2026年底推理降价', '推理单价下降50%', 0.75, '2026-12-01', 'pending', ?, ?, ?)
            """,
            (pred_id, pred_rel, now, now),
        )
    due = list_due_predictions(coord.db, as_of=date(2026, 12, 2))
    assert len(due) == 1 and due[0]["id"] == pred_id
    reviewed = review_prediction(
        coord,
        pred_id,
        outcome="verified",
        actual_result="推理单价实测下降62%",
        analysis="硬件迭代叠加MoE优化",
    )
    assert reviewed["review_status"] == "reviewed" and reviewed["review_outcome"] == "verified"
    assert list_due_predictions(coord.db, as_of=date(2026, 12, 2)) == []
