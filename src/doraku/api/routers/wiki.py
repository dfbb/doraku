from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.storage.coordinator import CitationValidationError
from doraku.storage.markdown import parse_markdown_file

router = APIRouter(prefix="/api/v1", tags=["wiki"], dependencies=[Depends(require_auth)])


class WikiPagePut(BaseModel):
    path: str
    title: str | None = None
    body: str
    frontmatter: dict[str, Any] | None = None
    validate_refs: bool = False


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

    return {
        **doc_dict,
        "body": body,
        "versions": versions,
        "blocks": blocks,
        "rating": dict(rating) if rating else None,
        "discoveries": discoveries,
        "related_topics": related_topics,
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
