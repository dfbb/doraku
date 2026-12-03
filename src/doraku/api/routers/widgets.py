from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.config import local_today

router = APIRouter(prefix="/api/v1/widgets", tags=["widgets"], dependencies=[Depends(require_auth)])


def _build_widget_cards(
    c: DorakuContainer,
    *,
    limit: int = 5,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    today = local_today(c.cfg.timezone).isoformat()
    public_host = "127.0.0.1" if c.cfg.host in {"0.0.0.0", "::", ""} else c.cfg.host
    base_url = f"http://{public_host}:{c.cfg.port}"
    enabled_map = {p["plugin_id"]: bool(p["enabled"]) for p in c.registry.list_plugins()}

    with c.db.connect() as conn:
        rec_total = conn.execute(
            "SELECT COUNT(*) FROM daily_recommendations WHERE rec_date = ?",
            (today,),
        ).fetchone()[0]
        rec_rows = conn.execute(
            """
            SELECT dr.doc_id, d.title, d.published_at,
                   CASE
                       WHEN d.source_type = 'bookmark' THEN COALESCE(
                           NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                           d.source_type
                       )
                       ELSE d.source_type
                   END AS source_type,
                   dr.reason,
                   COALESCE(r.display_score, 3) AS score
            FROM daily_recommendations dr
            JOIN documents d ON d.id = dr.doc_id
            LEFT JOIN ratings r ON r.doc_id = d.id
            WHERE dr.rec_date = ?
            ORDER BY dr.rank_order ASC
            LIMIT ?
            """,
            (today, limit),
        ).fetchall()
        prop_rows = conn.execute(
            """
            SELECT id, title, proposal_type, old_statement, proposed_statement, created_at
            FROM proposals
            WHERE status = 'pending'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        pending_count = conn.execute("SELECT COUNT(*) FROM proposals WHERE status = 'pending'").fetchone()[0]

    cards = [
        {
            "card_id": "today_reading",
            "title": "今日推荐阅读",
            "enabled": enabled_map.get("today_reading", True),
            "badge_count": int(rec_total),
            "items": [
                {
                    "id": r["doc_id"],
                    "title": r["title"],
                    "subtitle": r["reason"],
                    "score": r["score"],
                    "published_at": r["published_at"],
                    "source_type": r["source_type"],
                    "deep_link": f"{base_url}/reading?doc={r['doc_id']}",
                }
                for r in rec_rows
            ],
            "updated_at": now_iso,
            "deep_link": f"{base_url}/reading",
        },
        {
            "card_id": "pending_proposals",
            "title": "待审观点提案",
            "enabled": enabled_map.get("pending_proposals", True),
            "badge_count": int(pending_count),
            "items": [
                {
                    "id": p["id"],
                    "title": p["title"],
                    "subtitle": p["proposed_statement"] or p["proposal_type"],
                    "old_statement": p["old_statement"] or "",
                    "proposed_statement": p["proposed_statement"] or "",
                    "proposal_type": p["proposal_type"],
                    "deep_link": f"{base_url}/wiki?proposal={p['id']}",
                }
                for p in prop_rows
            ],
            "updated_at": now_iso,
            "deep_link": f"{base_url}/wiki?tab=proposals",
        },
    ]
    if include_disabled:
        return cards
    return [card for card in cards if card["enabled"]]


@router.get("/cards")
async def get_widget_cards(
    limit: int = Query(5, ge=1, le=20),
    include_disabled: bool = Query(False),
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return _build_widget_cards(c, limit=limit, include_disabled=include_disabled)


@router.get("/cards/{card_id}")
async def get_widget_card_by_id(
    card_id: str,
    limit: int = Query(5, ge=1, le=20),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    for card in _build_widget_cards(c, limit=limit, include_disabled=True):
        if card["card_id"] == card_id:
            return card
    raise HTTPException(status_code=404, detail=f"Unknown widget card: {card_id}")
