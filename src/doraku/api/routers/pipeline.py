from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container

router = APIRouter(prefix="/api/v1/pipeline", tags=["pipeline"], dependencies=[Depends(require_auth)])

_RESUME_TASKS: set[asyncio.Task[Any]] = set()


class PipelineStartBody(BaseModel):
    sources: list[str] | None = None
    mark_wizard_completed: bool = False
    bookmark_max_per_source: int = Field(50, ge=1, le=500)


class PipelineResumeBody(BaseModel):
    run_id: str | None = None
    retry_failed: bool = True


class CheckpointRetryBody(BaseModel):
    run_id: str
    stage: str
    item_key: str


def _resolve_default_sources(c: DorakuContainer) -> list[str]:
    enabled = [
        str(p["plugin_id"])
        for p in c.registry.list_plugins()
        if p.get("enabled") and str(p.get("plugin_id") or "") not in {"active_search", "rss"}
    ]
    return ["rss", *enabled]


@router.get("/status")
async def get_pipeline_status(
    run_id: str | None = None,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return c.pipeline.get_status(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/start")
async def start_pipeline_endpoint(
    body: PipelineStartBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    resolved_sources = (
        [str(s).strip().lower() for s in body.sources if str(s).strip()]
        if body.sources is not None
        else _resolve_default_sources(c)
    )
    active_run_id: str | None = next(
        (rid for rid, task in c.pipeline._media_tasks.items() if not task.done()),
        None,
    )
    try:
        run_id = c.pipeline.start_media_pipeline(
            sources=resolved_sources,
            bookmark_max_per_source=body.bookmark_max_per_source,
            run_id=active_run_id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if body.mark_wizard_completed:
        c.db.set_app_state("wizard_completed", "1")

    return {
        "run_id": run_id,
        "status": "running",
        "wizard_completed": c.db.is_wizard_completed(c.cfg.vault_dir),
        "sources": resolved_sources,
    }


@router.post("/resume")
async def resume_pipeline_endpoint(
    body: PipelineResumeBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    target_run_id = body.run_id
    with c.db.connect() as conn:
        if target_run_id is not None:
            row = conn.execute("SELECT id, status FROM pipeline_runs WHERE id = ?", (target_run_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail=f"Unknown pipeline run: {target_run_id}")
        else:
            row = conn.execute(
                """
                SELECT id, status FROM pipeline_runs
                WHERE status IN ('running', 'completed_with_errors', 'failed', 'paused', 'awaiting_media')
                ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, created_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return {"run_id": None, "status": "idle", "retry_failed": body.retry_failed}
            target_run_id = str(row["id"])

    if str(row["status"]) == "completed":
        return {
            "run_id": target_run_id,
            "status": "completed",
            "retry_failed": body.retry_failed,
        }

    async def _run_resume() -> None:
        try:
            await c.pipeline.resume_unfinished_runs(run_id=target_run_id, retry_failed=body.retry_failed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            c.logger.log("ERROR", "api.pipeline", f"background resume failed: {exc}", job_id=target_run_id)

    task = asyncio.create_task(_run_resume())
    _RESUME_TASKS.add(task)
    task.add_done_callback(_RESUME_TASKS.discard)
    await asyncio.sleep(0)

    actual_status = c.pipeline.get_status(target_run_id)["status"]
    return {
        "run_id": target_run_id,
        "status": actual_status,
        "retry_failed": body.retry_failed,
    }


@router.post("/checkpoints/retry")
async def retry_pipeline_checkpoint_endpoint(
    body: CheckpointRetryBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await c.pipeline.retry_checkpoint(body.run_id, body.stage, body.item_key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
