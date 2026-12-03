from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import mimetypes
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.llm.cold_start import synthesize_personal_core_drafts
from doraku.llm.router import bind_llm_usage_context
from doraku.storage.coordinator import CitationValidationError
from doraku.storage.markdown import parse_markdown_file
from doraku.storage.profile_cards import (
    add_profile_card,
    delete_profile_card,
    load_profile_cards,
    update_profile_card,
)

router = APIRouter(prefix="/api/v1", tags=["wiki"], dependencies=[Depends(require_auth)])

_SOURCE_LABELS: dict[str, str] = {
    "zhihu": "知乎",
    "weibo": "微博",
    "x": "X",
    "youtube": "YouTube",
    "hackernews": "Hacker News",
    "rss": "RSS",
    "web": "网页",
    "book": "电子书",
    "upload": "本地上传",
    "personal_interview": "采访",
    "personal_speech": "演讲",
    "personal_note": "笔记",
}

_REGEN_TASKS: dict[int, asyncio.Task[None]] = {}
_REGEN_STATUS: dict[int, dict[str, Any]] = {}


def _source_label(channel: str, source_type: str) -> str:
    ch = (channel or "").strip().lower()
    st = (source_type or "").strip().lower()
    if ch and ch not in {"bookmark", "personal_import"} and ch in _SOURCE_LABELS:
        return _SOURCE_LABELS[ch]
    if st in _SOURCE_LABELS:
        return _SOURCE_LABELS[st]
    return ch or st or "未知来源"


class WikiPagePut(BaseModel):
    path: str
    title: str | None = None
    body: str
    frontmatter: dict[str, Any] | None = None
    validate_refs: bool = False


class ProfileCardCreateBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    detail: str = ""
    bucket: str = ""
    after_id: str | None = None


class ProfileCardUpdateBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    detail: str = ""
    bucket: str | None = None


class FocusReclassifyBody(BaseModel):
    focus_ids: list[str] | None = None
    force_all: bool = False


class ProfileRegenerateBody(BaseModel):
    kind: Literal["methodology", "worldview", "me_core"] = "me_core"


@router.get("/search")
async def search_endpoint(
    q: str = Query(..., min_length=1),
    scope: str | None = Query(None),
    limit: int = Query(30, ge=1, le=100),
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return c.db.search_fts(q, scope=scope, limit=limit)


@router.get("/wiki/tree")
async def get_wiki_tree(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    c.coord.reconcile_external_edits()
    with c.db.connect() as conn:
        rows = conn.execute(
            "SELECT rel_path, page_id, page_type, title, status, updated_at FROM wiki_pages ORDER BY page_type, rel_path"
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/wiki/page")
async def get_wiki_page(
    path: str = Query(...),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        norm_rel, abs_path = c.coord._resolve_in_vault(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not abs_path.exists():
        raise HTTPException(status_code=404, detail=f"Wiki page not found: {norm_rel}")
    parsed = parse_markdown_file(abs_path)
    page_id = str(parsed.frontmatter.get("id") or "").strip()
    backlinks: list[dict[str, Any]] = []
    if page_id:
        escaped_id = page_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with c.db.connect() as conn:
            backlinks = [
                dict(r)
                for r in conn.execute(
                    "SELECT from_rel_path, target_ref FROM page_links WHERE target_ref LIKE ? ESCAPE '\\'",
                    (f"{escaped_id}%",),
                ).fetchall()
            ]
    return {
        "path": norm_rel,
        "frontmatter": parsed.frontmatter,
        "body": parsed.body,
        "backlinks": backlinks,
    }


@router.put("/wiki/page")
async def put_wiki_page(
    payload: WikiPagePut,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        norm_rel, abs_path = c.coord._resolve_in_vault(payload.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not (norm_rel.startswith("wiki/") or norm_rel.startswith("skills/")):
        raise HTTPException(
            status_code=400,
            detail=f"Wiki page edits are restricted to wiki/ or skills/ paths: {norm_rel}",
        )

    existing_fm: dict[str, Any] = (
        dict(parse_markdown_file(abs_path).frontmatter) if abs_path.exists() else {}
    )
    if payload.frontmatter:
        existing_fm.update(payload.frontmatter)
    if payload.title is not None:
        existing_fm["title"] = payload.title
    try:
        c.coord.save_wiki_page(
            norm_rel,
            existing_fm,
            payload.body,
            validate_refs=payload.validate_refs,
            log_event=("wiki_edit", str(existing_fm.get("title") or norm_rel)),
        )
    except CitationValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    c.coord.rebuild_index_md()
    return {"path": norm_rel, "status": "saved"}


@router.get("/documents/{doc_id}")
async def get_document_detail(
    doc_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    with c.db.connect() as conn:
        doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc is None:
            raise HTTPException(status_code=404, detail=f"Document not found: {doc_id}")
        versions = [
            dict(v)
            for v in conn.execute(
                "SELECT version, content_hash, rel_path, created_at FROM document_versions WHERE doc_id = ? ORDER BY version ASC",
                (doc_id,),
            ).fetchall()
        ]
        blocks = [
            dict(b)
            for b in conn.execute(
                """
                SELECT block_id, locator_type, speaker_role, speaker_name, timestamp, start_line, end_line, snippet
                FROM doc_blocks
                WHERE doc_id = ? AND version = ?
                ORDER BY start_line ASC
                """,
                (doc_id, doc["current_version"]),
            ).fetchall()
        ]
        rating = conn.execute("SELECT * FROM ratings WHERE doc_id = ?", (doc_id,)).fetchone()
        discoveries = [
            dict(d)
            for d in conn.execute(
                "SELECT channel, discovered_at, origin_ref, collector_note FROM discoveries WHERE doc_id = ? ORDER BY id ASC",
                (doc_id,),
            ).fetchall()
        ]
        related_topics = [
            dict(t)
            for t in conn.execute(
                """
                SELECT DISTINCT wp.rel_path, wp.title
                FROM page_links pl
                JOIN wiki_pages wp ON wp.rel_path = pl.from_rel_path
                WHERE pl.target_doc_id = ? AND wp.page_type IN ('topic', 'me')
                ORDER BY wp.updated_at DESC
                LIMIT 10
                """,
                (doc_id,),
            ).fetchall()
        ]

    abs_path = c.coord.vault_dir / str(doc["rel_path"])
    body = parse_markdown_file(abs_path).body if abs_path.exists() else ""
    body_lines = body.replace("\r\n", "\n").split("\n")
    for blk in blocks:
        s_line = max(1, int(blk.get("start_line") or 1))
        e_line = max(s_line, int(blk.get("end_line") or s_line))
        full_para = "\n".join(body_lines[s_line - 1 : e_line]).strip()
        blk["text"] = full_para or str(blk.get("snippet") or "")

    doc_dict = dict(doc)
    first_channel = str(discoveries[0].get("channel") or "").strip() if discoveries else ""
    resolved_channel = first_channel or str(doc_dict.get("source_type") or "")
    doc_dict["channel"] = resolved_channel
    if doc_dict.get("source_type") == "bookmark" and resolved_channel and resolved_channel != "bookmark":
        doc_dict["source_type"] = resolved_channel
    doc_dict["source_label"] = _source_label(resolved_channel, str(doc_dict.get("source_type") or ""))

    with c.db.connect() as conn:
        focus_tags = [
            dict(r)
            for r in conn.execute(
                """
                SELECT focus_id, focus_title, reason
                FROM document_focus_tags
                WHERE doc_id = ?
                ORDER BY classified_at DESC, focus_title ASC
                """,
                (doc_id,),
            ).fetchall()
        ]

    return {
        **doc_dict,
        "body": body,
        "versions": versions,
        "blocks": blocks,
        "rating": dict(rating) if rating else None,
        "discoveries": discoveries,
        "related_topics": related_topics,
        "focus_tags": focus_tags,
    }


def _enrich_focus_response(c: DorakuContainer, payload: dict[str, Any]) -> dict[str, Any]:
    with c.db.connect() as conn:
        counts = {
            str(r["focus_id"]): int(r["cnt"])
            for r in conn.execute(
                """
                SELECT t.focus_id, COUNT(*) AS cnt
                FROM document_focus_tags t
                JOIN documents d ON d.id = t.doc_id
                WHERE d.status = 'active' AND d.is_self = 0
                GROUP BY t.focus_id
                """
            ).fetchall()
        }
        total_docs = int(
            conn.execute("SELECT COUNT(*) FROM documents WHERE status = 'active' AND is_self = 0").fetchone()[0]
        )
    for item in payload.get("items") or []:
        item["doc_count"] = counts.get(str(item["id"]), 0)
    payload["total_docs"] = total_docs
    payload["reclassify"] = (
        c.focus_reclassifier.status()
        if c.focus_reclassifier is not None
        else {"running": False, "done": 0, "total": 0, "phase": "", "target_focus_ids": [], "last_error": ""}
    )
    return payload


@router.get("/wiki/profile/{kind}")
async def get_wiki_profile(
    kind: Literal["focus", "methodology", "worldview"],
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    payload = load_profile_cards(c.coord, kind)
    if kind == "focus":
        if c.focus_reclassifier is not None:
            c.focus_reclassifier.enqueue_unclassified_if_needed()
        return _enrich_focus_response(c, payload)
    payload["regenerate"] = _REGEN_STATUS.get(
        id(c.db),
        {"running": False, "phase": "", "last_error": "", "updated_at": None},
    )
    return payload


@router.post("/wiki/profile/{kind}/items")
async def create_wiki_profile_item(
    kind: Literal["focus", "methodology", "worldview"],
    body: ProfileCardCreateBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        res = add_profile_card(
            c.coord,
            kind,
            title=body.title,
            detail=body.detail,
            bucket=body.bucket,
            after_id=body.after_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    reclassify_triggered = False
    if kind == "focus" and c.focus_reclassifier is not None:
        reclassify_triggered = c.focus_reclassifier.enqueue([str(res["item"]["id"])])
        _enrich_focus_response(c, res)
    res["reclassify_triggered"] = reclassify_triggered
    return res


@router.put("/wiki/profile/{kind}/items/{item_id}")
async def update_wiki_profile_item(
    kind: Literal["focus", "methodology", "worldview"],
    item_id: str,
    body: ProfileCardUpdateBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        res = update_profile_card(
            c.coord,
            kind,
            item_id,
            title=body.title,
            detail=body.detail,
            bucket=body.bucket,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    reclassify_triggered = False
    if kind == "focus" and c.focus_reclassifier is not None:
        if item_id in (res.get("diff") or {}).get("modified", []):
            reclassify_triggered = c.focus_reclassifier.enqueue([item_id])
        _enrich_focus_response(c, res)
    res["reclassify_triggered"] = reclassify_triggered
    return res


@router.delete("/wiki/profile/{kind}/items/{item_id}")
async def delete_wiki_profile_item(
    kind: Literal["focus", "methodology", "worldview"],
    item_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        res = delete_profile_card(c.coord, kind, item_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if kind == "focus":
        _enrich_focus_response(c, res)
    return res


@router.post("/wiki/focus/reclassify")
async def trigger_focus_reclassify(
    body: FocusReclassifyBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    if c.focus_reclassifier is None:
        return {"triggered": False, "reclassify": {"running": False}}
    load_profile_cards(c.coord, "focus")
    if body.force_all:
        with c.db.connect() as conn:
            fids = [str(r["id"]) for r in conn.execute("SELECT id FROM focus_items ORDER BY sort_order").fetchall()]
        triggered = c.focus_reclassifier.enqueue(fids)
    elif body.focus_ids:
        triggered = c.focus_reclassifier.enqueue(body.focus_ids)
    else:
        triggered = c.focus_reclassifier.enqueue_unclassified_if_needed()
    return {"triggered": triggered, "reclassify": c.focus_reclassifier.status()}


@router.post("/wiki/profile/regenerate")
async def regenerate_personal_core_profiles(
    body: ProfileRegenerateBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    db_key = id(c.db)
    existing_task = _REGEN_TASKS.get(db_key)
    if existing_task is not None and not existing_task.done():
        return {"started": False, "status": _REGEN_STATUS.get(db_key, {"running": True})}

    _REGEN_STATUS[db_key] = {
        "running": True,
        "phase": "正在备份旧版并重新归纳高层次方法论与世界观",
        "last_error": "",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    async def _run_regen() -> None:
        try:
            c.coord.git.ensure_repo()
            c.coord.git.tag_current("pre-regenerate-core", f"Snapshot before regenerating {body.kind}")

            def _on_progress(done: int, total: int, phase: str) -> None:
                _REGEN_STATUS[db_key] = {
                    "running": True,
                    "phase": f"{phase} ({done}/{total})",
                    "last_error": "",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }

            with bind_llm_usage_context("regenerate_me_core", "draft_me_core"):
                await synthesize_personal_core_drafts(c.coord, c.llm_router, on_progress=_on_progress)
            _REGEN_STATUS[db_key] = {
                "running": False,
                "phase": "已完成高层次归纳",
                "last_error": "",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _REGEN_STATUS[db_key] = {
                "running": False,
                "phase": "归纳失败",
                "last_error": str(exc)[:300],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }

    task = asyncio.create_task(_run_regen())
    _REGEN_TASKS[db_key] = task
    return {"started": True, "status": _REGEN_STATUS[db_key]}


@router.get("/wiki/focus/{focus_id}/documents")
async def list_focus_documents(
    focus_id: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    with c.db.connect() as conn:
        focus_row = conn.execute("SELECT id, title, bucket, detail FROM focus_items WHERE id = ?", (focus_id,)).fetchone()
        if focus_row is None:
            raise HTTPException(status_code=404, detail=f"Focus category not found: {focus_id}")
        total = int(
            conn.execute(
                """
                SELECT COUNT(*)
                FROM document_focus_tags t
                JOIN documents d ON d.id = t.doc_id
                WHERE t.focus_id = ? AND d.status = 'active' AND d.is_self = 0
                """,
                (focus_id,),
            ).fetchone()[0]
        )
        rows = conn.execute(
            """
            SELECT d.id AS doc_id, d.title, d.source_type, d.author, d.published_at,
                   d.created_at, d.canonical_url, t.reason,
                   COALESCE(
                       NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                       d.source_type
                   ) AS channel
            FROM document_focus_tags t
            JOIN documents d ON d.id = t.doc_id
            WHERE t.focus_id = ? AND d.status = 'active' AND d.is_self = 0
            ORDER BY d.created_at DESC, d.id DESC
            LIMIT ? OFFSET ?
            """,
            (focus_id, limit, offset),
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        ch = str(r["channel"] or "")
        st = str(r["source_type"] or "")
        items.append(
            {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "source_type": st,
                "channel": ch,
                "source_label": _source_label(ch, st),
                "author": r["author"],
                "published_at": r["published_at"],
                "created_at": r["created_at"],
                "canonical_url": r["canonical_url"],
                "reason": r["reason"],
            }
        )
    return {
        "focus_id": focus_row["id"],
        "focus_title": focus_row["title"],
        "bucket": focus_row["bucket"],
        "detail": focus_row["detail"],
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": items,
    }


@router.get("/wiki/search")
async def search_wiki_documents(
    q: str = Query(..., min_length=1),
    limit: int = Query(50, ge=1, le=200),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    cleaned_q = q.strip()
    if not cleaned_q:
        return {"query": "", "total": 0, "items": []}

    fts_hits = c.db.search_fts(cleaned_q, scope="raw", limit=limit) if len(cleaned_q) >= 3 else []
    ordered_ids: list[str] = []
    snippet_map: dict[str, str] = {}
    for h in fts_hits:
        did = str(h["doc_id"])
        if did not in snippet_map:
            ordered_ids.append(did)
            snippet_map[did] = str(h.get("snippet") or "")

    with c.db.connect() as conn:
        if len(ordered_ids) < limit:
            like = f"%{cleaned_q}%"
            like_rows = conn.execute(
                """
                SELECT d.id, COALESCE(
                    (SELECT b.snippet FROM doc_blocks b WHERE b.doc_id = d.id AND b.version = d.current_version ORDER BY b.start_line LIMIT 1),
                    ''
                ) AS lead_snippet
                FROM documents d
                WHERE d.status = 'active' AND d.is_self = 0
                  AND (d.title LIKE ? OR d.author LIKE ?)
                ORDER BY d.created_at DESC, d.id DESC
                LIMIT ?
                """,
                (like, like, limit),
            ).fetchall()
            for r in like_rows:
                did = str(r["id"])
                if did not in snippet_map:
                    ordered_ids.append(did)
                    snippet_map[did] = str(r["lead_snippet"] or "")[:160]
                if len(ordered_ids) >= limit:
                    break

        if not ordered_ids:
            return {"query": cleaned_q, "total": 0, "items": []}

        ph = ",".join("?" for _ in ordered_ids)
        doc_rows = conn.execute(
            f"""
            SELECT d.id AS doc_id, d.title, d.source_type, d.author, d.published_at,
                   d.created_at, d.canonical_url,
                   COALESCE(
                       NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                       d.source_type
                   ) AS channel
            FROM documents d
            WHERE d.status = 'active' AND d.is_self = 0 AND d.id IN ({ph})
            """,
            tuple(ordered_ids),
        ).fetchall()
        doc_map = {str(r["doc_id"]): dict(r) for r in doc_rows}

        tag_rows = conn.execute(
            f"SELECT doc_id, focus_id, focus_title FROM document_focus_tags WHERE doc_id IN ({ph})",
            tuple(ordered_ids),
        ).fetchall()
        tags_by_doc: dict[str, list[dict[str, str]]] = {}
        for tr in tag_rows:
            tags_by_doc.setdefault(str(tr["doc_id"]), []).append(
                {"focus_id": str(tr["focus_id"]), "focus_title": str(tr["focus_title"])}
            )

    items: list[dict[str, Any]] = []
    for did in ordered_ids:
        row = doc_map.get(did)
        if row is None:
            continue
        ch = str(row["channel"] or "")
        st = str(row["source_type"] or "")
        items.append(
            {
                "doc_id": did,
                "title": row["title"],
                "source_type": st,
                "channel": ch,
                "source_label": _source_label(ch, st),
                "author": row["author"],
                "published_at": row["published_at"],
                "created_at": row["created_at"],
                "canonical_url": row["canonical_url"],
                "snippet": snippet_map.get(did, ""),
                "focus_tags": tags_by_doc.get(did, []),
            }
        )
    return {"query": cleaned_q, "total": len(items), "items": items}


@router.get("/wiki/outputs")
async def list_personal_outputs(
    kind: str | None = Query(None),
    q: str | None = Query(None),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    with c.db.connect() as conn:
        count_rows = conn.execute(
            """
            SELECT source_type, COUNT(*) AS cnt
            FROM documents
            WHERE is_self = 1 AND status = 'active'
              AND source_type IN ('personal_interview', 'personal_speech')
            GROUP BY source_type
            """
        ).fetchall()
        counts_map = {str(r["source_type"]): int(r["cnt"]) for r in count_rows}
        interview_cnt = counts_map.get("personal_interview", 0)
        speech_cnt = counts_map.get("personal_speech", 0)

        clauses = [
            "is_self = 1",
            "status = 'active'",
            "source_type IN ('personal_interview', 'personal_speech')",
        ]
        params: list[Any] = []
        if kind == "interview":
            clauses.append("source_type = 'personal_interview'")
        elif kind == "speech":
            clauses.append("source_type = 'personal_speech'")
        if q is not None and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(title LIKE ? OR occasion LIKE ?)")
            params.extend([like, like])

        where_sql = " AND ".join(clauses)
        total = int(conn.execute(f"SELECT COUNT(*) FROM documents WHERE {where_sql}", tuple(params)).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT id AS doc_id, title, source_type, occasion, published_at, created_at
            FROM documents
            WHERE {where_sql}
            ORDER BY COALESCE(NULLIF(published_at, ''), created_at) DESC, created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        st = str(r["source_type"] or "")
        out_kind = "interview" if st == "personal_interview" else "speech"
        items.append(
            {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "source_type": st,
                "output_kind": out_kind,
                "output_label": "采访" if out_kind == "interview" else "演讲",
                "occasion": r["occasion"],
                "published_at": r["published_at"],
                "created_at": r["created_at"],
            }
        )
    return {
        "total": total,
        "counts": {
            "all": interview_cnt + speech_cnt,
            "interview": interview_cnt,
            "speech": speech_cnt,
        },
        "items": items,
    }


@router.get("/wiki/versions")
async def list_wiki_versions(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    return {
        "tags": c.coord.git.list_tags(limit=50),
        "commits": c.coord.git.list_commits(limit=50),
    }


@router.get("/assets/{asset_path:path}")
async def get_vault_asset(
    asset_path: str,
    c: DorakuContainer = Depends(get_container),
) -> FileResponse:
    if not asset_path or "\x00" in asset_path:
        raise HTTPException(status_code=400, detail="Invalid asset path")
    assets_root = (c.coord.vault_dir / "raw" / "assets").resolve()
    candidate = (assets_root / Path(asset_path.lstrip("/"))).resolve()
    if not candidate.is_relative_to(assets_root) or candidate == assets_root or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    media_type, _ = mimetypes.guess_type(candidate.name)
    resolved_mime = media_type or "application/octet-stream"
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"}
    if candidate.suffix.lower() in {".svg", ".html", ".htm", ".xml"}:
        headers["Content-Disposition"] = f'attachment; filename="{candidate.name}"'
    return FileResponse(candidate, media_type=resolved_mime, headers=headers)


@router.get("/wiki/log")
async def get_wiki_log(c: DorakuContainer = Depends(get_container)) -> dict[str, str]:
    log_path = c.coord.vault_dir / "wiki" / "log.md"
    return {"content": log_path.read_text(encoding="utf-8") if log_path.exists() else ""}
