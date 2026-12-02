from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container

router = APIRouter(prefix="/api/v1", tags=["jobs_logs"], dependencies=[Depends(require_auth)])


class DebugModulesPatch(BaseModel):
    modules: list[str]


@router.get("/jobs")
async def list_jobs_endpoint(
    limit: int = Query(50, ge=1, le=200),
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return c.runner.list_jobs(limit=limit)


@router.get("/jobs/stream")
async def stream_jobs_endpoint(c: DorakuContainer = Depends(get_container)) -> StreamingResponse:
    async def _stream() -> AsyncIterator[str]:
        yield f"data: {json.dumps({'event': 'connected'})}\n\n"
        gen = c.event_bus.subscribe()
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(gen.__anext__(), timeout=20.0)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                except StopAsyncIteration:
                    break
        finally:
            await gen.aclose()

    return StreamingResponse(_stream(), media_type="text/event-stream")


@router.get("/jobs/{job_id}")
async def get_job_endpoint(
    job_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    job = c.runner.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
    return job


@router.post("/jobs/{job_id}/retry")
async def retry_job_endpoint(
    job_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        job = c.runner.retry_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    asyncio.create_task(c.runner.run_until_idle())
    return job


@router.post("/sources/{source_id}/sync")
async def sync_source_endpoint(
    source_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    job_id = c.runner.enqueue("sync_source", {"source_id": source_id}, dedup_key=f"source:{source_id}")
    asyncio.create_task(c.runner.run_until_idle())
    return {"job_id": job_id, "source_id": source_id, "status": "queued"}


@router.get("/logs")
async def query_logs_endpoint(
    level: str | None = Query(None),
    module: str | None = Query(None),
    job_id: str | None = Query(None),
    source: str | None = Query(None),
    since: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return c.logger.query(
        level=level,
        module=module,
        job_id=job_id,
        source=source,
        since=since,
        limit=limit,
    )


@router.patch("/logs/debug-modules")
async def patch_debug_modules(
    body: DebugModulesPatch,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    c.logger.set_debug_modules(set(body.modules))
    return {"debug_modules": sorted(set(body.modules))}
