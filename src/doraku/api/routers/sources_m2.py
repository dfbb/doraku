from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.llm.search_queries import SearchQueryPlan, generate_active_search_queries

router = APIRouter(prefix="/api/v1", tags=["sources_m2"], dependencies=[Depends(require_auth)])


class PluginEnabledPatch(BaseModel):
    enabled: bool


class PluginConfigPatch(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)


class CustomSearchQueryIn(BaseModel):
    platform: Literal["github", "arxiv", "x"]
    query: str
    intent: str = "explore"
    target_ref: str = ""
    rationale: str = ""


class ActiveSearchRequest(BaseModel):
    platforms: list[str] | None = None
    queries: list[CustomSearchQueryIn] | None = None
    limit_per_query: int = Field(5, ge=1, le=20)
    rate_new: bool = True


@router.get("/credentials/status")
async def get_credentials_status(c: DorakuContainer = Depends(get_container)) -> dict[str, dict[str, Any]]:
    return c.cookie_store.all_statuses()


@router.post("/credentials/cookies/upload")
async def upload_cookies_file(
    file: UploadFile = File(...),
    platform: str | None = Form(None),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    raw_bytes = await file.read()
    text = raw_bytes.decode("utf-8", errors="replace")
    try:
        imported = c.cookie_store.import_netscape_text(text, platform=platform or None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    statuses = c.cookie_store.all_statuses()
    # Refresh plugin statuses and auto-enable newly authenticated platforms immediately after cookie import
    for pid in imported:
        if c.registry.get_source(pid) is not None:
            if statuses.get(pid, {}).get("has_auth"):
                c.registry.set_enabled(pid, True)
            await c.registry.diagnose(pid)
    c.logger.log(
        "INFO",
        "api.credentials",
        "imported Netscape cookie jar",
        detail={"counts": imported},
    )
    return {"imported": imported, "statuses": statuses}


@router.delete("/credentials/cookies/{platform}")
async def delete_platform_cookies(
    platform: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    norm_platform = platform.strip().lower()
    try:
        cleared = c.cookie_store.clear_platform(norm_platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if c.registry.get_source(norm_platform) is not None:
        await c.registry.diagnose(norm_platform)
    return {"platform": norm_platform, "cleared": cleared}


@router.post("/credentials/agent-reach/{platform}/login")
async def start_agent_reach_login(
    platform: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    norm_platform = platform.strip().lower()
    try:
        return await c.agent_reach_login.start_login(norm_platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/credentials/agent-reach/{platform}/sync")
async def sync_agent_reach_cookies(
    platform: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    norm_platform = platform.strip().lower()
    try:
        res = await c.agent_reach_login.sync_cookies(norm_platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    statuses = c.cookie_store.all_statuses()
    plugin_status: dict[str, Any] | None = None
    if c.registry.get_source(norm_platform) is not None:
        if statuses.get(norm_platform, {}).get("has_auth"):
            c.registry.set_enabled(norm_platform, True)
        report = await c.registry.diagnose(norm_platform)
        plugin_status = {
            "plugin_id": report.plugin_id,
            "status": report.status,
            "message": report.message,
            "details": report.details,
        }
    return {
        **res,
        "plugin_status": plugin_status,
        "statuses": statuses,
    }


@router.patch("/plugins/{plugin_id}")
async def patch_plugin_enabled(
    plugin_id: str,
    body: PluginEnabledPatch,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        item = c.registry.set_enabled(plugin_id, body.enabled)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"id": item["plugin_id"], **item}


@router.patch("/plugins/{plugin_id}/config")
async def patch_plugin_config(
    plugin_id: str,
    body: PluginConfigPatch,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        item = c.registry.update_config(plugin_id, body.config)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if c.registry.get_source(plugin_id) is not None:
        await c.registry.diagnose(plugin_id)
    return {"id": item["plugin_id"], **item}


@router.get("/search/plans")
async def preview_active_search_plans(
    platforms: str | None = Query(None, description="Comma-separated platforms: github,arxiv,x"),
    max_queries: int = Query(9, ge=1, le=20),
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    plat_list = [p.strip() for p in platforms.split(",") if p.strip()] if platforms else None
    plans = await generate_active_search_queries(
        c.coord,
        c.llm_router,
        platforms=plat_list,
        max_queries=max_queries,
    )
    return {"plans": [p.to_dict() for p in plans]}


@router.post("/search/active")
async def trigger_active_search(
    body: ActiveSearchRequest | None = None,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    req = body or ActiveSearchRequest()
    payload: dict[str, Any] = {
        "platforms": req.platforms,
        "limit_per_query": req.limit_per_query,
        "rate_new": req.rate_new,
    }
    if req.queries is not None:
        payload["queries"] = [
            SearchQueryPlan(
                platform=q.platform,
                query=q.query,
                intent=q.intent,
                target_ref=q.target_ref,
                rationale=q.rationale,
            ).to_dict()
            for q in req.queries
        ]
    job_id = c.runner.enqueue("active_search", payload)
    asyncio.create_task(c.runner.run_until_idle())
    return {"job_id": job_id, "status": "queued"}
