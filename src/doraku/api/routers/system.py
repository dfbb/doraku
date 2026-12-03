from __future__ import annotations

import secrets
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from doraku.api.auth import extract_bearer_token, require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.config import save_config

router = APIRouter(prefix="/api/v1", tags=["system"])


class ConfigPatch(BaseModel):
    owner_names: list[str] | None = None
    timezone: str | None = None
    daily_schedule_hour: int | None = None
    daily_schedule_minute: int | None = None
    strong_default_model: str | None = None


@router.get("/health")
async def get_health(request: Request, c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    provided = extract_bearer_token(request)
    authed = bool(provided and c.session_token and secrets.compare_digest(provided, c.session_token))
    if not authed:
        return {"status": "ok"}

    with c.db.connect() as conn:
        docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        pending_props = conn.execute("SELECT COUNT(*) FROM proposals WHERE status = 'pending'").fetchone()[0]
        running_legacy_jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')").fetchone()[0]
        running_pipeline_runs = conn.execute(
            "SELECT COUNT(*) FROM pipeline_runs WHERE status = 'running'"
        ).fetchone()[0]
        running_jobs = running_legacy_jobs + running_pipeline_runs
        degraded_sources = conn.execute(
            "SELECT COUNT(*) FROM sources WHERE enabled = 1 AND health_status = 'degraded'"
        ).fetchone()[0]
    return {
        "status": "ok",
        "vault_dir": str(c.cfg.vault_dir),
        "documents": docs,
        "pending_proposals": pending_props,
        "running_jobs": running_jobs,
        "degraded_sources": degraded_sources,
        "wizard_completed": c.db.is_wizard_completed(c.cfg.vault_dir),
    }


@router.get("/config", dependencies=[Depends(require_auth)])
async def get_config_endpoint(c: DorakuContainer = Depends(get_container)) -> dict[str, Any]:
    return c.cfg.model_dump(mode="json")


@router.patch("/config", dependencies=[Depends(require_auth)])
async def patch_config_endpoint(
    body: ConfigPatch,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    if body.owner_names is not None:
        c.cfg.owner_names = body.owner_names
    if body.timezone is not None:
        try:
            new_tz = ZoneInfo(body.timezone)
        except ZoneInfoNotFoundError as exc:
            raise HTTPException(status_code=400, detail=f"Unknown timezone: {body.timezone}") from exc
        c.cfg.timezone = body.timezone
        c.scheduler.timezone_name = body.timezone
        c.scheduler.tz = new_tz
    if body.daily_schedule_hour is not None:
        c.cfg.daily_schedule_hour = body.daily_schedule_hour
        c.scheduler.daily_hour = body.daily_schedule_hour
    if body.daily_schedule_minute is not None:
        c.cfg.daily_schedule_minute = body.daily_schedule_minute
        c.scheduler.daily_minute = body.daily_schedule_minute
    if body.strong_default_model is not None:
        if body.strong_default_model not in c.cfg.strong_models:
            raise HTTPException(status_code=400, detail=f"Unknown strong model: {body.strong_default_model}")
        c.cfg.strong_default_model = body.strong_default_model
        ep = c.cfg.strong_models[body.strong_default_model]
        provider = ep.provider_name or ("sudocode-gpt" if body.strong_default_model.startswith("gpt-") else "sudocode-claude")
        c.work_service.default_model = body.strong_default_model
        c.work_service.default_provider = provider
        c.chat_service.default_model = body.strong_default_model
        c.chat_service.default_provider = provider
    save_config(c.cfg)
    return c.cfg.model_dump(mode="json")


@router.get("/plugins", dependencies=[Depends(require_auth)])
async def list_plugins_endpoint(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    items = c.registry.list_plugins()
    return [
        {
            "id": item["plugin_id"],
            **item,
        }
        for item in items
    ]


@router.post("/plugins/{plugin_id}/diagnose", dependencies=[Depends(require_auth)])
async def diagnose_plugin_endpoint(
    plugin_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        report = await c.registry.diagnose(plugin_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "plugin_id": report.plugin_id,
        "status": report.status,
        "message": report.message,
        "details": report.details,
    }
