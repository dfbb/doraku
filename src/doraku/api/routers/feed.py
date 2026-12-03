from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.api.routers.wiki import get_document_detail
from doraku.config import local_today
from doraku.ingest.dedup import canonicalize_url, ingest_document
from doraku.ingest.media import format_markdown, localize_markdown_images, unwrap_redirect_url
from doraku.ingest.plugins.base import ItemRef, SyncOutcome
from doraku.llm.focus_classifier import classify_documents_for_focus_items
from doraku.llm.rating import rate_document, set_manual_rating, set_stance
from doraku.storage.markdown import new_id

router = APIRouter(prefix="/api/v1", tags=["feed"], dependencies=[Depends(require_auth)])

_RSS_OPEN_BG_TASKS: set[asyncio.Task[Any]] = set()
_RSS_OPEN_LOCKS: dict[tuple[int, str], tuple[asyncio.Lock, int]] = {}


@asynccontextmanager
async def _entry_open_lock(c: DorakuContainer, entry_id: str) -> AsyncIterator[None]:
    key = (id(c.db), entry_id)
    existing = _RSS_OPEN_LOCKS.get(key)
    if existing is None:
        lock = asyncio.Lock()
        waiters = 0
    else:
        lock, waiters = existing
    _RSS_OPEN_LOCKS[key] = (lock, waiters + 1)
    try:
        async with lock:
            yield
    finally:
        cur = _RSS_OPEN_LOCKS.get(key)
        if cur is not None:
            _, rem = cur
            if rem <= 1:
                _RSS_OPEN_LOCKS.pop(key, None)
            else:
                _RSS_OPEN_LOCKS[key] = (lock, rem - 1)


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


def _schedule_rss_post_ingest(c: DorakuContainer, doc_id: str) -> None:
    async def _run() -> None:
        try:
            await rate_document(c.coord, c.llm_router, doc_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            c.logger.log("WARN", "api.rss_open", f"background rating failed for {doc_id}: {exc}")
        try:
            await classify_documents_for_focus_items(c.coord, c.llm_router, doc_ids=[doc_id])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            c.logger.log("WARN", "api.rss_open", f"background focus tag failed for {doc_id}: {exc}")

    task = asyncio.create_task(_run())
    _RSS_OPEN_BG_TASKS.add(task)
    task.add_done_callback(_RSS_OPEN_BG_TASKS.discard)


@router.get("/rss/entries")
async def list_rss_entries(
    source_id: str | None = None,
    q: str | None = None,
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if source_id is not None and source_id.strip():
        clauses.append("source_id = ?")
        params.append(source_id.strip())
    if status is not None and status.strip():
        clauses.append("status = ?")
        params.append(status.strip())
    if q is not None and q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(title LIKE ? OR summary LIKE ? OR author LIKE ? OR source_name LIKE ?)")
        params.extend([like, like, like, like])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with c.db.connect() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM rss_entries {where_sql}", tuple(params)).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT id, source_id, source_name, external_id, title, url, canonical_url,
                   author, published_at, summary, ingested_doc_id, status, discovered_at, updated_at
            FROM rss_entries
            {where_sql}
            ORDER BY COALESCE(published_at, discovered_at) DESC, discovered_at DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [dict(r) for r in rows],
    }


@router.post("/rss/entries/{entry_id}/open")
async def open_rss_entry(
    entry_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    async with _entry_open_lock(c, entry_id):
        with c.db.connect() as conn:
            entry = conn.execute("SELECT * FROM rss_entries WHERE id = ?", (entry_id,)).fetchone()
            if entry is None:
                raise HTTPException(status_code=404, detail=f"RSS entry not found: {entry_id}")
            existing_doc_id = str(entry["ingested_doc_id"] or "").strip()
            if existing_doc_id:
                doc_exists = conn.execute("SELECT 1 FROM documents WHERE id = ?", (existing_doc_id,)).fetchone() is not None
                if doc_exists:
                    if entry["status"] != "ingested":
                        now = datetime.now(timezone.utc).isoformat()
                        conn.execute(
                            "UPDATE rss_entries SET status = 'ingested', updated_at = ? WHERE id = ?",
                            (now, entry_id),
                        )
                    return await get_document_detail(existing_doc_id, c)

        item = ItemRef(
            source_id=str(entry["source_id"]),
            external_id=str(entry["external_id"]),
            title=str(entry["title"]),
            url=str(entry["url"]),
            author=str(entry["author"] or ""),
            published_at=entry["published_at"],
            summary=str(entry["summary"] or ""),
            metadata={"feed_name": str(entry["source_name"] or "")},
        )
        fetched = await c.rss_plugin.fetch_item_content(item)
        if (
            fetched.outcome
            in {
                SyncOutcome.CONTENT_FETCH_FAILED,
                SyncOutcome.AUTH_EXPIRED,
                SyncOutcome.UNAVAILABLE,
                SyncOutcome.RATE_LIMITED,
            }
            and not (fetched.body or "").strip()
        ):
            raise HTTPException(
                status_code=502,
                detail=fetched.error or f"Failed to fetch RSS entry: {fetched.outcome.value}",
            )

        raw_body = format_markdown(fetched.body or item.summary or item.title) + "\n"
        canonical = unwrap_redirect_url(fetched.canonical_url or item.url)
        norm_url = canonicalize_url(canonical)
        target_doc_id = new_id("doc_")
        if norm_url:
            with c.db.connect() as conn:
                existing_row = conn.execute(
                    "SELECT id FROM documents WHERE canonical_url = ? LIMIT 1",
                    (norm_url,),
                ).fetchone()
                if existing_row is not None:
                    target_doc_id = str(existing_row["id"])

        attachments: list[str] = []
        if "![" in raw_body:
            async with httpx.AsyncClient(
                headers={"User-Agent": "Doraku/0.1 (+rss)"},
                timeout=15.0,
                follow_redirects=True,
            ) as img_client:
                raw_body, attachments = await localize_markdown_images(
                    raw_body,
                    vault_dir=c.coord.vault_dir,
                    doc_id=target_doc_id,
                    client=img_client,
                )
            raw_body = raw_body.rstrip("\n") + "\n"

        ingest_res = ingest_document(
            c.coord,
            title=fetched.title or item.title,
            body=raw_body,
            source_type="rss",
            channel="rss",
            origin_ref=str(entry["url"] or entry["external_id"]),
            author=fetched.author or item.author,
            published_at=fetched.published_at or item.published_at,
            canonical_url=canonical,
            attachments=attachments,
            doc_id_override=target_doc_id,
        )
        now = datetime.now(timezone.utc).isoformat()
        with c.db.connect() as conn:
            conn.execute(
                "UPDATE rss_entries SET ingested_doc_id = ?, status = 'ingested', updated_at = ? WHERE id = ?",
                (ingest_res.doc_id, now, entry_id),
            )

        _schedule_rss_post_ingest(c, ingest_res.doc_id)
        return await get_document_detail(ingest_res.doc_id, c)
