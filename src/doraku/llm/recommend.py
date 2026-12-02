from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from doraku.config import local_today
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import parse_markdown_file


class RecommendItemSignal(BaseModel):
    doc_id: str
    topic: str = "general"
    focus_relevance: float = Field(default=0.5, ge=0.0, le=1.0)
    novelty: float = Field(default=0.5, ge=0.0, le=1.0)
    why_read_today: str = "高密度一手内容，值得今日精读。"


class RecommendRankOutput(BaseModel):
    items: list[RecommendItemSignal] = Field(default_factory=list)


def _load_focus_text(coord: StorageCoordinator) -> str:
    focus_path = coord.vault_dir / "wiki" / "me" / "focus.md"
    if not focus_path.exists():
        return "通用科技、AI 工程与产业研究"
    return parse_markdown_file(focus_path).body


async def build_today_recommendations(
    coord: StorageCoordinator,
    router: Any,
    *,
    limit: int = 20,
    max_per_topic: int = 4,
    rec_date: date | None = None,
    timezone_name: str = "Asia/Shanghai",
) -> list[dict[str, Any]]:
    today_str = (rec_date or local_today(timezone_name)).isoformat()
    focus_text = _load_focus_text(coord)

    with coord.db.connect() as conn:
        candidates = [
            dict(r)
            for r in conn.execute(
                """
                SELECT d.id, d.title, d.source_type, d.author, d.published_at,
                       d.evidence_cluster_id, d.rel_path, d.created_at,
                       COALESCE(r.display_score, r.auto_score, 3) AS display_score,
                       COALESCE(r.auto_reason, '') AS auto_reason,
                       COALESCE(r.stance, 'unmarked') AS stance,
                       COALESCE((SELECT b.snippet FROM doc_blocks b
                                 WHERE b.doc_id = d.id AND b.version = d.current_version
                                 ORDER BY b.start_line LIMIT 1), '') AS lead_snippet
                FROM documents d
                LEFT JOIN ratings r ON r.doc_id = d.id
                WHERE d.is_self = 0 AND d.status = 'active'
                ORDER BY COALESCE(r.display_score, r.auto_score, 3) DESC, d.created_at DESC
                LIMIT 100
                """
            ).fetchall()
        ]
        neg_rows = conn.execute(
            """
            SELECT topic_key, COUNT(*) AS cnt
            FROM user_feedback
            WHERE feedback_type = 'less_like_this'
            GROUP BY topic_key
            """
        ).fetchall()
        neg_penalties = {str(r["topic_key"]): min(0.35, 0.1 * int(r["cnt"])) for r in neg_rows}

    if not candidates:
        return []

    listing = "\n".join(
        f"- {c['id']} | {c['title']} | score={c['display_score']} | {str(c['lead_snippet'])[:140]}"
        for c in candidates
    )
    prompt = (
        "请结合用户当前关注焦点，为以下候选材料标注 topic、focus_relevance(0-1)、novelty(0-1) "
        "和一句中文推荐理由 why_read_today（解释为什么今天值得读，不混淆材料质量与立场）。\n\n"
        f"用户焦点：\n{focus_text}\n\n候选材料：\n{listing}"
    )
    ranked = await router.complete_json(prompt, RecommendRankOutput, model_alias="batch")
    sig_map = {item.doc_id: item for item in ranked.items}

    scored_cards: list[dict[str, Any]] = []
    for cand in candidates:
        doc_id = str(cand["id"])
        sig = sig_map.get(doc_id)
        topic = sig.topic if sig else "general"
        focus_rel = sig.focus_relevance if sig else 0.5
        novelty = sig.novelty if sig else 0.5
        why = (sig.why_read_today if sig and sig.why_read_today else cand["auto_reason"]) or "高密度内容值得今日阅读"

        quality_norm = float(cand["display_score"] or 3) / 5.0
        penalty = neg_penalties.get(topic, 0.0)
        composite = max(0.0, quality_norm * 0.40 + focus_rel * 0.35 + novelty * 0.15 + 0.10 - penalty)

        scored_cards.append(
            {
                "doc_id": doc_id,
                "title": cand["title"],
                "source_type": cand["source_type"],
                "author": cand["author"],
                "display_score": int(cand["display_score"] or 3),
                "stance": cand["stance"],
                "topic": topic,
                "why_read_today": why,
                "score": round(composite, 4),
                "evidence_cluster_id": cand["evidence_cluster_id"],
                "rel_path": cand["rel_path"],
                "related_docs": [],
            }
        )

    scored_cards.sort(key=lambda item: item["score"], reverse=True)

    # Collapse same evidence_cluster_id into one primary card + related_docs list
    collapsed: list[dict[str, Any]] = []
    cluster_leaders: dict[str, dict[str, Any]] = {}
    for card in scored_cards:
        cid = card["evidence_cluster_id"]
        if cid:
            leader = cluster_leaders.get(cid)
            if leader is None:
                cluster_leaders[cid] = card
                collapsed.append(card)
            else:
                leader["related_docs"].append(
                    {
                        "doc_id": card["doc_id"],
                        "title": card["title"],
                        "display_score": card["display_score"],
                        "stance": card["stance"],
                    }
                )
        else:
            collapsed.append(card)

    # Enforce per-topic domain quota
    selected: list[dict[str, Any]] = []
    topic_counts: dict[str, int] = {}
    for card in collapsed:
        if len(selected) >= limit:
            break
        topic = card["topic"]
        if topic_counts.get(topic, 0) >= max_per_topic:
            continue
        topic_counts[topic] = topic_counts.get(topic, 0) + 1
        selected.append(card)

    now_iso = datetime.now(timezone.utc).isoformat()
    with coord.db.connect() as conn:
        conn.execute("DELETE FROM daily_recommendations WHERE rec_date = ?", (today_str,))
        for rank, card in enumerate(selected, start=1):
            conn.execute(
                """
                INSERT INTO daily_recommendations(
                    rec_date, doc_id, rank_order, topic_key, reason, bucket, score, created_at
                ) VALUES (?, ?, ?, ?, ?, 'primary', ?, ?)
                """,
                (
                    today_str,
                    card["doc_id"],
                    rank,
                    card["topic"],
                    card["why_read_today"],
                    card["score"],
                    now_iso,
                ),
            )

    return selected
