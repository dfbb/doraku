from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.storage.coordinator import CitationValidationError
from doraku.storage.markdown import parse_markdown_file

router = APIRouter(prefix="/api/v1", tags=["chat_works"], dependencies=[Depends(require_auth)])


class ChatSessionCreate(BaseModel):
    title: str = "新研究对话"
    context_refs: list[dict[str, Any]] = Field(default_factory=list)
    model: str | None = None


class ChatMessageBody(BaseModel):
    text: str
    model: str | None = None


class ViewpointRefInput(BaseModel):
    id: str
    version: int = 1


class WorkGenerateBody(BaseModel):
    work_type: Literal["ppt", "blog", "social"]
    skill_name: str
    topic: str
    audience: str = ""
    duration_min: int | None = None
    viewpoint_refs: list[ViewpointRefInput] = Field(default_factory=list)
    instructions: str = ""
    session_id: str | None = None
    model: str | None = None


class WorkSourceUpdate(BaseModel):
    source_md: str


class ReexportBody(BaseModel):
    instructions: str = ""
    model: str | None = None


def _sse_line(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/chat/sessions")
async def list_chat_sessions(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return c.chat_service.list_sessions()


@router.post("/chat/sessions")
async def create_chat_session(
    body: ChatSessionCreate,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    return c.chat_service.create_session(body.title, body.context_refs, model=body.model)


@router.get("/chat/sessions/{session_id}/messages")
async def list_chat_messages(
    session_id: str,
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    try:
        c.chat_service.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return c.chat_service.get_messages(session_id)


@router.post("/chat/sessions/{session_id}/messages")
async def send_chat_message(
    session_id: str,
    body: ChatMessageBody,
    c: DorakuContainer = Depends(get_container),
) -> StreamingResponse:
    try:
        c.chat_service.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def _stream() -> AsyncIterator[str]:
        try:
            async for ev in c.chat_service.send_message(session_id, body.text, model=body.model):
                yield _sse_line(ev)
        except Exception as exc:
            yield _sse_line({"type": "error", "error": str(exc)})

    return StreamingResponse(_stream(), media_type="text/event-stream")


@router.get("/skills")
async def list_skills(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    skills_dir = c.coord.vault_dir / "skills"
    out: list[dict[str, Any]] = []
    if skills_dir.exists():
        for child in sorted(skills_dir.iterdir()):
            md = child / "SKILL.md"
            if child.is_dir() and md.exists():
                parsed = parse_markdown_file(md)
                out.append(
                    {
                        "name": str(parsed.frontmatter.get("name") or child.name),
                        "slug": child.name,
                        "description": str(parsed.frontmatter.get("description") or ""),
                        "rel_path": md.relative_to(c.coord.vault_dir).as_posix(),
                    }
                )
    return out


@router.get("/works")
async def list_works_endpoint(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return c.work_service.list_works()


@router.post("/works/generate")
async def generate_work_endpoint(
    body: WorkGenerateBody,
    c: DorakuContainer = Depends(get_container),
) -> StreamingResponse:
    vp_refs = [(v.id, v.version) for v in body.viewpoint_refs]

    async def _stream() -> AsyncIterator[str]:
        try:
            async for ev in c.work_service.generate_work(
                body.work_type,
                body.skill_name,
                topic=body.topic,
                audience=body.audience,
                duration_min=body.duration_min,
                viewpoint_refs=vp_refs,
                instructions=body.instructions,
                session_id=body.session_id,
                model=body.model,
            ):
                yield _sse_line(ev)
        except Exception as exc:
            yield _sse_line({"type": "error", "error": str(exc)})

    return StreamingResponse(_stream(), media_type="text/event-stream")


@router.get("/works/{work_id}")
async def get_work_endpoint(
    work_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return c.work_service.get_work(work_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/works/{work_id}/source")
async def update_work_source_endpoint(
    work_id: str,
    body: WorkSourceUpdate,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return c.work_service.update_work_source(work_id, body.source_md)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CitationValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/works/{work_id}/finalize")
async def finalize_work_endpoint(
    work_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return c.work_service.finalize_work(work_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/works/{work_id}/export-pptx")
async def reexport_pptx_endpoint(
    work_id: str,
    body: ReexportBody,
    c: DorakuContainer = Depends(get_container),
) -> StreamingResponse:
    try:
        c.work_service.get_work(work_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def _stream() -> AsyncIterator[str]:
        async for ev in c.work_service.reexport_pptx(work_id, instructions=body.instructions, model=body.model):
            yield _sse_line(ev)

    return StreamingResponse(_stream(), media_type="text/event-stream")


@router.get("/works/{work_id}/download/pptx")
async def download_pptx_endpoint(
    work_id: str,
    c: DorakuContainer = Depends(get_container),
) -> FileResponse:
    try:
        work = c.work_service.get_work(work_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    pptx_path = Path(work["pptx_path"]) if work["pptx_path"] else None
    if not pptx_path or not pptx_path.exists():
        raise HTTPException(status_code=404, detail="PPTX file not available for this work")
    return FileResponse(
        path=pptx_path,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=f"{work['title']}.pptx",
    )
