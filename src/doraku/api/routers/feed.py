from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.config import local_today
from doraku.llm.rating import set_manual_rating, set_stance

router = APIRouter(prefix="/api/v1", tags=["feed"], dependencies=[Depends(require_auth)])


class RatingPatch(BaseModel):
    score: int = Field(..., ge=1, le=5)


class StancePatch(BaseModel):
    stance: str


class FeedFeedbackBody(BaseModel):
    doc_id: str | None = None
    topic_key: str = ""
    feedback_type: str = "less_like_this"
    note: str = ""


def _derive_fallback_topic(collector_note: str, channel: str) -> str:
    note = (collector_note or "").strip()
    if note.lower().startswith("zhihu collection:"):
        coll = note.split(":", 1)[1].strip()
        if coll:
            return coll
    if note == "Weibo favorite & like":
        return "微博收藏与点赞"
    if note == "Weibo like":
        return "微博点赞"
    if note == "Weibo favorite":
        return "微博收藏"
    if note.lower().startswith("x bookmark & like"):
        return "X 收藏与喜欢"
    if note.lower().startswith("x like"):
        return "X 喜欢"
    if note.lower().startswith("x bookmark"):
        return "X 收藏"
    if note.lower().startswith("youtube playlist:"):
        pl = note.split(":", 1)[1].strip()
        if pl:
            return pl
    if channel and channel != "bookmark":
        return "待归类"
    return "待归类"


def _normalize_source_fields(item: dict[str, Any], *, is_fallback: bool) -> dict[str, Any]:
    channel = str(item.get("channel") or "").strip()
    raw_type = str(item.get("source_type") or "").strip()
    resolved_channel = channel or raw_type
    item["channel"] = resolved_channel
    if raw_type == "bookmark" and resolved_channel and resolved_channel != "bookmark":
        item["source_type"] = resolved_channel
    note = str(item.pop("collector_note", "") or "")
    if is_fallback:
        item["topic"] = _derive_fallback_topic(note, resolved_channel)
    return item


@router.get("/feed/today")
async def get_today_feed(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    today = local_today(c.cfg.timezone).isoformat()
    with c.db.connect() as conn:
        is_fallback = False
        rows = conn.execute(
            """
            SELECT dr.rank_order, dr.topic_key AS topic, dr.reason AS why_read_today, dr.score,
                   d.id AS doc_id, d.title, d.source_type, d.author, d.published_at, d.rel_path,
                   d.canonical_url, d.evidence_cluster_id,
                   COALESCE(
                       NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                       d.source_type
                   ) AS channel,
                   (SELECT disc.collector_note FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1) AS collector_note,
                   COALESCE(r.display_score, r.auto_score, 3) AS display_score,
                   r.auto_score, r.manual_score, COALESCE(r.stance, 'unmarked') AS stance
            FROM daily_recommendations dr
            JOIN documents d ON d.id = dr.doc_id
            LEFT JOIN ratings r ON r.doc_id = d.id
            WHERE dr.rec_date = ?
            ORDER BY dr.rank_order ASC
            """,
            (today,),
        ).fetchall()
        if not rows:
            is_fallback = True
            # Fallback to recent rated/unrated non-self docs if today's batch hasn't run yet
            rows = conn.execute(
                """
                SELECT 0 AS rank_order, d.source_type AS topic,
                       COALESCE(r.auto_reason, '新收录材料') AS why_read_today,
                       0.0 AS score,
                       d.id AS doc_id, d.title, d.source_type, d.author, d.published_at, d.rel_path,
                       d.canonical_url, d.evidence_cluster_id,
                       COALESCE(
                           NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                           d.source_type
                       ) AS channel,
                       (SELECT disc.collector_note FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1) AS collector_note,
                       COALESCE(r.display_score, r.auto_score, 3) AS display_score,
                       r.auto_score, r.manual_score, COALESCE(r.stance, 'unmarked') AS stance
                FROM documents d
                LEFT JOIN ratings r ON r.doc_id = d.id
                WHERE d.is_self = 0 AND d.status = 'active'
                ORDER BY COALESCE(r.display_score, r.auto_score, 3) DESC, d.created_at DESC
                LIMIT 20
                """
            ).fetchall()

        items = [_normalize_source_fields(dict(r), is_fallback=is_fallback) for r in rows]
        cluster_ids = {str(it["evidence_cluster_id"]) for it in items if it.get("evidence_cluster_id")}
        cluster_map: dict[str, list[dict[str, Any]]] = {}
        if cluster_ids:
            placeholders = ",".join("?" for _ in cluster_ids)
            cl_rows = conn.execute(
                f"""
                SELECT d.id AS doc_id, d.title, d.evidence_cluster_id,
                       COALESCE(r.display_score, r.auto_score, 3) AS display_score,
                       COALESCE(r.stance, 'unmarked') AS stance
                FROM documents d
                LEFT JOIN ratings r ON r.doc_id = d.id
                WHERE d.status = 'active' AND d.evidence_cluster_id IN ({placeholders})
                ORDER BY COALESCE(r.display_score, r.auto_score, 3) DESC, d.created_at DESC
                """,
                tuple(cluster_ids),
            ).fetchall()
            for cr in cl_rows:
                cluster_map.setdefault(str(cr["evidence_cluster_id"]), []).append(dict(cr))
        for it in items:
            cid = str(it.get("evidence_cluster_id") or "")
            it["related_docs"] = [
                {
                    "doc_id": r["doc_id"],
                    "title": r["title"],
                    "display_score": r["display_score"],
                    "stance": r["stance"],
                }
                for r in cluster_map.get(cid, [])
                if r["doc_id"] != it["doc_id"]
            ]

        pending_props = conn.execute("SELECT COUNT(*) FROM proposals WHERE status = 'pending'").fetchone()[0]
        due_preds = conn.execute(
            "SELECT COUNT(*) FROM predictions WHERE review_status = 'pending' AND deadline <= ?",
            (today,),
        ).fetchone()[0]
        degraded = [
            dict(s)
            for s in conn.execute(
                "SELECT id, name, last_error FROM sources WHERE enabled = 1 AND health_status = 'degraded' LIMIT 10"
            ).fetchall()
        ]
    return {
        "date": today,
        "items": items,
        "sidebar": {
            "pending_proposals": pending_props,
            "due_predictions": due_preds,
            "degraded_sources": degraded,
        },
    }


@router.post("/feed/refresh")
async def refresh_feed_endpoint(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    job_id = c.runner.enqueue("daily_digest", {}, dedup_key="feed:refresh")
    asyncio.create_task(c.runner.run_until_idle())
    return {"job_id": job_id, "status": "queued"}


@router.patch("/documents/{doc_id}/rating")
async def patch_document_rating(
    doc_id: str,
    body: RatingPatch,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return set_manual_rating(c.coord, doc_id, body.score)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/documents/{doc_id}/stance")
async def patch_document_stance(
    doc_id: str,
    body: StancePatch,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return set_stance(c.coord, doc_id, body.stance)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/feed/feedback")
async def post_feed_feedback(
    body: FeedFeedbackBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with c.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO user_feedback(doc_id, topic_key, feedback_type, note, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (body.doc_id, body.topic_key, body.feedback_type, body.note, now),
        )
    return {"status": "recorded", "topic_key": body.topic_key, "feedback_type": body.feedback_type}
