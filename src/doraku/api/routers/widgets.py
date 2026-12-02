from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.config import local_today

router = APIRouter(prefix="/api/v1/widgets", tags=["widgets"], dependencies=[Depends(require_auth)])


def _build_widget_cards(c: DorakuContainer) -> list[dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    today = local_today(c.cfg.timezone).isoformat()
    public_host = "127.0.0.1" if c.cfg.host in {"0.0.0.0", "::", ""} else c.cfg.host
    base_url = f"http://{public_host}:{c.cfg.port}"

    with c.db.connect() as conn:
        rec_rows = conn.execute(
            """
            SELECT dr.doc_id, d.title, dr.reason, COALESCE(r.display_score, 3) AS score
            FROM daily_recommendations dr
            JOIN documents d ON d.id = dr.doc_id
            LEFT JOIN ratings r ON r.doc_id = d.id
            WHERE dr.rec_date = ?
            ORDER BY dr.rank_order ASC
            LIMIT 5
            """,
            (today,),
        ).fetchall()
        prop_rows = conn.execute(
            """
            SELECT id, title, proposal_type, created_at
            FROM proposals
            WHERE status = 'pending'
            ORDER BY created_at DESC
            LIMIT 5
            """
        ).fetchall()
        pending_count = conn.execute("SELECT COUNT(*) FROM proposals WHERE status = 'pending'").fetchone()[0]

    return [
        {
            "card_id": "today_reading",
            "title": "今日推荐阅读",
            "badge_count": len(rec_rows),
            "items": [
                {
                    "id": r["doc_id"],
                    "title": r["title"],
                    "subtitle": r["reason"],
                    "score": r["score"],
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
            "badge_count": pending_count,
            "items": [
                {
                    "id": p["id"],
                    "title": p["title"],
                    "subtitle": p["proposal_type"],
                    "deep_link": f"{base_url}/wiki?proposal={p['id']}",
                }
                for p in prop_rows
            ],
            "updated_at": now_iso,
            "deep_link": f"{base_url}/wiki?tab=proposals",
        },
    ]


@router.get("/cards")
async def get_widget_cards(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return _build_widget_cards(c)


@router.get("/cards/{card_id}")
async def get_widget_card_by_id(
    card_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    for card in _build_widget_cards(c):
        if card["card_id"] == card_id:
            return card
    raise HTTPException(status_code=404, detail=f"Unknown widget card: {card_id}")
