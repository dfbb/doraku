from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.config import save_config
from doraku.ingest.files import import_uploaded_file, import_url
from doraku.ingest.personal import import_personal_file, scan_personal_directory
from doraku.ingest.plugins.base import AgentReachAdapter
from doraku.ingest.plugins.rss import import_opml
from doraku.llm.cold_start import confirm_cold_start_drafts
from doraku.storage.markdown import new_id, parse_markdown_file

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


class WizardStatePatchBody(BaseModel):
    wizard_step: int | None = Field(None, ge=1, le=3)
    wizard_completed: bool | None = None


class PersonalDirPreviewBody(BaseModel):
    path: str


class PersonalDirImportBody(BaseModel):
    path: str
    owner_names: list[str] | None = None


def _parse_owner_names(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(x).strip() for x in loaded if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in re.split(r"[,，;；\n]+", text) if part.strip()]


def _validate_upload_relative_path(raw_rel: str) -> Path:
    if not raw_rel or not raw_rel.strip():
        raise HTTPException(status_code=400, detail="Empty relative_path is not allowed")
    if "\x00" in raw_rel or "\\" in raw_rel:
        raise HTTPException(status_code=400, detail=f"Invalid relative_path: {raw_rel}")
    if raw_rel.startswith("/") or raw_rel.endswith("/"):
        raise HTTPException(status_code=400, detail=f"Invalid relative_path: {raw_rel}")
    pure = PurePosixPath(raw_rel)
    if pure.is_absolute() or not pure.parts:
        raise HTTPException(status_code=400, detail=f"Invalid relative_path: {raw_rel}")
    for part in pure.parts:
        if part in {"", ".", ".."}:
            raise HTTPException(status_code=400, detail=f"Path traversal not allowed in relative_path: {raw_rel}")
    if ":" in pure.parts[0] and len(pure.parts[0]) >= 2 and pure.parts[0][1] == ":":
        raise HTTPException(status_code=400, detail=f"Drive prefix not allowed in relative_path: {raw_rel}")
    return Path(*pure.parts)


def _read_draft_statuses(c: DorakuContainer) -> dict[str, dict[str, Any]]:
    drafts: dict[str, dict[str, Any]] = {}
    for kind, rel_path in _DRAFT_REL_MAP.items():
        abs_path = c.coord.vault_dir / rel_path
        if abs_path.exists():
            parsed = parse_markdown_file(abs_path)
            drafts[kind] = {
                "exists": True,
                "rel_path": rel_path,
                "status": str(parsed.frontmatter.get("status", "draft")),
            }
        else:
            drafts[kind] = {"exists": False, "rel_path": rel_path, "status": "missing"}
    return drafts


@router.get("/wizard")
async def get_wizard_state_endpoint(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    completed = c.db.is_wizard_completed(c.cfg.vault_dir)
    raw_step = c.db.get_app_state("wizard_step", "1")
    try:
        step = max(1, min(3, int(raw_step)))
    except ValueError:
        step = 1
    with c.db.connect() as conn:
        personal_docs = int(conn.execute("SELECT COUNT(*) FROM documents WHERE is_self = 1").fetchone()[0])
        external_docs = int(conn.execute("SELECT COUNT(*) FROM documents WHERE is_self = 0").fetchone()[0])
        rss_sources = int(conn.execute("SELECT COUNT(*) FROM sources WHERE plugin_id = 'rss'").fetchone()[0])
        rss_entries = int(conn.execute("SELECT COUNT(*) FROM rss_entries").fetchone()[0])
    browser_ready = await asyncio.to_thread(c.agent_reach_login.check_browser_ready)
    latest = c.pipeline.get_status(None)
    return {
        "wizard_completed": completed,
        "first_run": not completed,
        "wizard_step": step,
        "personal_docs_dir": c.cfg.personal_docs_dir,
        "owner_names": list(c.cfg.owner_names),
        "counts": {
            "personal_docs": personal_docs,
            "external_docs": external_docs,
            "rss_sources": rss_sources,
            "rss_entries": rss_entries,
        },
        "drafts": _read_draft_statuses(c),
        "cookie_statuses": c.cookie_store.all_statuses(),
        "agent_reach_browser": browser_ready,
        "latest_run": {
            "run_id": latest["run_id"],
            "kind": latest["kind"],
            "status": latest["status"],
            "current_stage": latest["current_stage"],
        },
    }


@router.post("/wizard/state")
async def update_wizard_state_endpoint(
    body: WizardStatePatchBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    if body.wizard_step is not None:
        c.db.set_app_state("wizard_step", str(body.wizard_step))
    if body.wizard_completed is not None:
        c.db.set_app_state("wizard_completed", "1" if body.wizard_completed else "0")
    completed = c.db.is_wizard_completed(c.cfg.vault_dir)
    raw_step = c.db.get_app_state("wizard_step", "1")
    try:
        step = max(1, min(3, int(raw_step)))
    except ValueError:
        step = 1
    return {
        "wizard_completed": completed,
        "first_run": not completed,
        "wizard_step": step,
    }


@router.post("/personal-dir/preview")
async def preview_personal_dir_endpoint(body: PersonalDirPreviewBody) -> dict[str, Any]:
    raw_path = (body.path or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="Personal directory path must not be empty")
    target_dir = Path(raw_path).expanduser()
    try:
        scanned = scan_personal_directory(target_dir)
    except (FileNotFoundError, NotADirectoryError, PermissionError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    categories: dict[str, int] = {}
    for entry in scanned:
        st = str(entry["source_type"])
        categories[st] = categories.get(st, 0) + 1
    return {
        "path": str(target_dir),
        "total_files": len(scanned),
        "categories": categories,
        "preview": [
            {
                "rel_path": entry["rel_path"],
                "source_type": entry["source_type"],
                "size_bytes": entry["size_bytes"],
            }
            for entry in scanned[:50]
        ],
        "truncated": len(scanned) > 50,
    }


@router.post("/personal-dir/import")
async def import_personal_dir_endpoint(
    body: PersonalDirImportBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    raw_path = (body.path or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="Personal directory path must not be empty")
    target_dir = Path(raw_path).expanduser()
    resolved_owners = (
        [n.strip() for n in body.owner_names if n.strip()]
        if body.owner_names is not None
        else list(c.cfg.owner_names)
    )
    try:
        run_id = c.pipeline.start_personal_import(target_dir, owner_names=resolved_owners)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (FileNotFoundError, NotADirectoryError, PermissionError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    c.cfg.personal_docs_dir = str(target_dir)
    if body.owner_names is not None:
        c.cfg.owner_names = resolved_owners
    save_config(c.cfg)
    return {
        "run_id": run_id,
        "status": "running",
        "personal_docs_dir": c.cfg.personal_docs_dir,
        "owner_names": list(c.cfg.owner_names),
    }


@router.post("/personal-dir/upload")
async def upload_personal_dir_endpoint(
    files: list[UploadFile] = File(...),
    relative_paths: list[str] = Form(...),
    owner_names: str = Form(""),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="At least one file must be uploaded")
    if len(relative_paths) != len(files):
        raise HTTPException(status_code=400, detail="relative_paths count must match files count")

    validated_paths = [_validate_upload_relative_path(raw_rel) for raw_rel in relative_paths]
    parsed_owners = _parse_owner_names(owner_names)
    effective_owner_names = parsed_owners or list(c.cfg.owner_names)

    staging_dir = c.cfg.runtime_dir / "staging" / new_id("personal_upload_")
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_root = staging_dir.resolve()
    try:
        for upload_file, rel_subpath in zip(files, validated_paths):
            dest = (staging_dir / rel_subpath).resolve()
            if not dest.is_relative_to(staging_root) or dest == staging_root:
                raise HTTPException(status_code=400, detail=f"Unsafe upload destination: {rel_subpath}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(await upload_file.read())
    except HTTPException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Failed to stage uploaded files: {exc}") from exc

    try:
        scanned = scan_personal_directory(staging_dir)
        if not scanned:
            raise ValueError("No supported personal documents found in uploaded files")
        run_id = c.pipeline.start_personal_import(staging_dir, owner_names=effective_owner_names)
    except RuntimeError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (FileNotFoundError, NotADirectoryError, PermissionError, ValueError, OSError) as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if parsed_owners:
        c.cfg.owner_names = parsed_owners
        save_config(c.cfg)

    return {
        "run_id": run_id,
        "status": "running",
        "staged_files": len(files),
        "staging_dir": str(staging_dir),
        "owner_names": effective_owner_names,
    }


@router.get("/rss-sources")
async def list_rss_sources_endpoint(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    with c.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.name, s.url, s.enabled, s.health_status, s.last_error,
                   s.last_synced_at, s.created_at, s.updated_at,
                   COUNT(e.id) AS entry_count
            FROM sources s
            LEFT JOIN rss_entries e ON e.source_id = s.id
            WHERE s.plugin_id = 'rss'
            GROUP BY s.id
            ORDER BY s.created_at DESC, s.name ASC
            """
        ).fetchall()
    items = [
        {
            "id": str(r["id"]),
            "name": str(r["name"]),
            "url": str(r["url"]),
            "enabled": bool(r["enabled"]),
            "health_status": str(r["health_status"]),
            "last_error": str(r["last_error"] or ""),
            "last_synced_at": r["last_synced_at"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "entry_count": int(r["entry_count"] or 0),
        }
        for r in rows
    ]
    return {"total": len(items), "items": items}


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
        res = import_opml(c.db, xml_text)
        if c.registry.get_source("rss") is not None:
            c.registry.set_enabled("rss", True)
        return res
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
