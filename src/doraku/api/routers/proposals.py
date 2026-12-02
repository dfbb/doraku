from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from doraku.api.auth import require_auth
from doraku.api.deps import DorakuContainer, get_container
from doraku.llm.proposals import (
    apply_proposal_action,
    edit_viewpoint_directly,
    list_due_predictions,
    review_prediction,
)
from doraku.storage.coordinator import CitationValidationError

router = APIRouter(prefix="/api/v1", tags=["proposals"], dependencies=[Depends(require_auth)])


class SelectionProposalBody(BaseModel):
    text: str
    source_id: str = ""


class ProposalActionBody(BaseModel):
    action: Literal["approve", "edit_approve", "needs_evidence", "defer", "reject"]
    edited_statement: str | None = None
    edited_conditions: str | None = None
    revision_reason: str = ""


class DirectViewpointEditBody(BaseModel):
    new_statement: str
    new_conditions: str = ""
    revision_reason: str = ""


class PredictionReviewBody(BaseModel):
    outcome: str
    actual_result: str
    analysis: str
    missing_data: str = ""


@router.get("/proposals")
async def list_proposals(
    status: str | None = Query(None),
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    with c.db.connect() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM proposals WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM proposals ORDER BY created_at DESC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["evidence_refs"] = json.loads(d.pop("evidence_refs_json", "[]") or "[]")
        d["applied_methods"] = json.loads(d.pop("applied_methods_json", "[]") or "[]")
        out.append(d)
    return out


@router.post("/proposals")
async def create_proposal_from_selection(
    body: SelectionProposalBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return c.chat_service.propose_from_selection(body.text, body.source_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/proposals/{prop_id}/action")
async def act_on_proposal(
    prop_id: str,
    body: ProposalActionBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return apply_proposal_action(
            c.coord,
            prop_id,
            action=body.action,
            edited_statement=body.edited_statement,
            edited_conditions=body.edited_conditions,
            revision_reason=body.revision_reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CitationValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        status_code = 409 if "already" in str(exc).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc


@router.get("/viewpoints")
async def list_viewpoints(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    with c.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT v.id, v.title, v.current_version, v.status, v.rel_path, v.updated_at,
                   vv.statement, vv.conditions
            FROM viewpoints v
            LEFT JOIN viewpoint_versions vv
              ON vv.viewpoint_id = v.id AND vv.version = v.current_version
            ORDER BY v.updated_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/viewpoints/{vp_id}/history")
async def get_viewpoint_history(
    vp_id: str,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    with c.db.connect() as conn:
        vp = conn.execute("SELECT * FROM viewpoints WHERE id = ?", (vp_id,)).fetchone()
        if vp is None:
            raise HTTPException(status_code=404, detail=f"Viewpoint not found: {vp_id}")
        vers = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM viewpoint_versions WHERE viewpoint_id = ? ORDER BY version ASC",
                (vp_id,),
            ).fetchall()
        ]
    for v in vers:
        v["evidence_refs"] = json.loads(v.pop("evidence_refs_json", "[]") or "[]")
    return {**dict(vp), "versions": vers}


@router.put("/viewpoints/{vp_id}")
async def direct_edit_viewpoint(
    vp_id: str,
    body: DirectViewpointEditBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return edit_viewpoint_directly(
            c.coord,
            vp_id,
            new_statement=body.new_statement,
            new_conditions=body.new_conditions,
            revision_reason=body.revision_reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/viewpoints/{vp_id}/affected-works")
async def get_viewpoint_affected_works(
    vp_id: str,
    c: DorakuContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return c.work_service.get_affected_works(vp_id)


@router.get("/predictions/due")
async def get_due_predictions_endpoint(c: DorakuContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return list_due_predictions(c.db, timezone_name=c.cfg.timezone)


@router.post("/predictions/{pred_id}/review")
async def review_prediction_endpoint(
    pred_id: str,
    body: PredictionReviewBody,
    c: DorakuContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return review_prediction(
            c.coord,
            pred_id,
            outcome=body.outcome,
            actual_result=body.actual_result,
            analysis=body.analysis,
            missing_data=body.missing_data,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
