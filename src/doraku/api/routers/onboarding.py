from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.ingest.files import import_uploaded_file, import_url
from doraku.ingest.personal import import_personal_file
from doraku.ingest.plugins.base import AgentReachAdapter
from doraku.ingest.plugins.rss import import_opml
from doraku.llm.cold_start import confirm_cold_start_drafts
from doraku.storage.markdown import parse_markdown_file

router = APIRouter(prefix="/api/v1/onboarding", tags=["onboarding"], dependencies=[Depends(require_auth)])

_DRAFT_REL_MAP = {
    "methodology": "wiki/me/methodology.md",
    "worldview": "wiki/me/worldview.md",
    "focus": "wiki/me/focus.md",
}


class UrlImportBody(BaseModel):
    url: str


class DraftUpdateBody(BaseModel):
    body: str


@router.post("/upload")
async def upload_file_endpoint(
    file: UploadFile = File(...),
    source_type: str = Form("upload"),
    is_self: bool = Form(False),
    import_as_skill: bool = Form(False),
    author: str = Form(""),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    filename = file.filename or "upload.md"
    raw_bytes = await file.read()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td) / Path(filename).name
        tmp_path.write_bytes(raw_bytes)
        ext = Path(filename).suffix.lower()
        is_binary_or_rich = ext in {
            ".pdf", ".epub", ".srt", ".vtt",
            ".mp3", ".m4a", ".wav", ".ogg", ".flac", ".mp4", ".mov", ".mkv", ".webm",
        }
        if (is_self or import_as_skill or source_type.startswith("personal_")) and not is_binary_or_rich:
            res = import_personal_file(
                c.coord,
                tmp_path,
                owner_names=c.cfg.owner_names or ([author] if author else []),
                source_type=source_type if source_type != "upload" else None,
                import_as_skill=import_as_skill,
            )
        else:
            effective_self = is_self or import_as_skill or source_type.startswith("personal_")
            resolved_author = author or (c.cfg.owner_names[0] if (effective_self and c.cfg.owner_names) else "")
            res = import_uploaded_file(
                c.coord,
                tmp_path,
                filename=filename,
                author=resolved_author,
                source_type=source_type,
                is_self=effective_self,
            )
    return {
        "doc_id": res.doc_id,
        "version": res.version,
        "deduplicated": res.deduplicated,
        "rel_path": res.rel_path,
    }


@router.post("/opml")
async def import_opml_endpoint(
    file: UploadFile = File(...),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, int]:
    xml_text = (await file.read()).decode("utf-8", errors="replace")
    try:
        return import_opml(c.db, xml_text)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid OPML: {exc}") from exc


@router.post("/url")
async def import_url_endpoint(
    body: UrlImportBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    ar_adapter = AgentReachAdapter(c.cfg.resolved_agent_reach_home(), c.logger)
    try:
        res = await import_url(c.coord, body.url, agent_reach=ar_adapter)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"URL import failed: {exc}") from exc
    return {
        "doc_id": res.doc_id,
        "version": res.version,
        "deduplicated": res.deduplicated,
        "rel_path": res.rel_path,
    }


@router.post("/start")
async def start_onboarding_endpoint(
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    job_id = c.runner.enqueue("onboarding_cold_start", {}, dedup_key="onboarding:cold_start")
    asyncio.create_task(c.runner.run_until_idle())
    return {"job_id": job_id, "status": "queued"}


@router.get("/drafts")
async def get_drafts_endpoint(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for kind, rel_path in _DRAFT_REL_MAP.items():
        abs_path = c.coord.vault_dir / rel_path
        if abs_path.exists():
            parsed = parse_markdown_file(abs_path)
            out[kind] = {
                "exists": True,
                "rel_path": rel_path,
                "status": parsed.frontmatter.get("status", "draft"),
                "frontmatter": parsed.frontmatter,
                "body": parsed.body,
            }
        else:
            out[kind] = {"exists": False, "rel_path": rel_path, "status": "missing", "frontmatter": {}, "body": ""}
    return out


@router.put("/drafts/{kind}")
async def update_draft_endpoint(
    kind: str,
    payload: DraftUpdateBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    rel_path = _DRAFT_REL_MAP.get(kind)
    if not rel_path:
        raise HTTPException(status_code=404, detail=f"Unknown draft kind: {kind}")
    abs_path = c.coord.vault_dir / rel_path
    fm: dict[str, Any] = (
        dict(parse_markdown_file(abs_path).frontmatter)
        if abs_path.exists()
        else {"id": f"me_{kind}", "title": kind, "status": "draft"}
    )
    c.coord.save_wiki_page(
        rel_path,
        fm,
        payload.body,
        validate_refs=False,
        log_event=("draft_edit", kind),
    )
    return {"kind": kind, "rel_path": rel_path, "status": fm.get("status", "draft")}


@router.post("/drafts/{kind}/confirm")
async def confirm_draft_endpoint(
    kind: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    if kind == "all":
        confirmed = confirm_cold_start_drafts(c.coord)
        return {"confirmed": list(confirmed.keys()), "status": "confirmed"}
    rel_path = _DRAFT_REL_MAP.get(kind)
    if not rel_path:
        raise HTTPException(status_code=404, detail=f"Unknown draft kind: {kind}")
    abs_path = c.coord.vault_dir / rel_path
    if not abs_path.exists():
        raise HTTPException(status_code=404, detail=f"Draft not generated yet: {kind}")
    parsed = parse_markdown_file(abs_path)
    fm = dict(parsed.frontmatter)
    fm["status"] = "confirmed"
    c.coord.save_wiki_page(
        rel_path,
        fm,
        parsed.body,
        validate_refs=False,
        log_event=("draft_confirm", kind),
    )
    return {"kind": kind, "status": "confirmed"}
