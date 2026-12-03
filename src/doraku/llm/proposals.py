from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from doraku.config import local_today
from doraku.storage.coordinator import StorageCoordinator, format_vault_filename
from doraku.storage.db import Database
from doraku.storage.markdown import new_id, parse_markdown_file
from doraku.storage.profile_cards import add_profile_card, strip_citations


def _unique_wiki_rel(coord: StorageCoordinator, dir_rel: str, source: str, title: str, ts: str) -> str:
    fname = format_vault_filename(source, title, timestamp=ts, timezone_name=coord.timezone_name)
    candidate = f"{dir_rel}/{fname}"
    seq = 2
    while (coord.vault_dir / candidate).exists():
        candidate = f"{dir_rel}/{fname[:-3]}_{seq}.md"
        seq += 1
    return candidate


class ProposalCheckOutput(BaseModel):
    material_change: bool = False
    proposal_type: Literal[
        "new_viewpoint",
        "revise_viewpoint",
        "methodology_patch",
        "worldview_patch",
        "prediction_draft",
    ] = "new_viewpoint"
    target_id: str = ""
    title: str = ""
    old_statement: str = ""
    proposed_statement: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    applied_methods: list[str] = Field(default_factory=list)
    model_inference_steps: str = ""
    strongest_counter: str = ""
    scope_conditions: str = ""
    verification_plan: str = ""
    deadline: str = ""
    confidence: float = Field(default=0.6, ge=0.0, le=1.0)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_str(timezone_name: str = "Asia/Shanghai") -> str:
    return local_today(timezone_name).isoformat()


def _norm_ref(ref: str) -> str:
    return str(ref).strip().lstrip("[").rstrip("]").strip()


async def generate_proposals_for_documents(
    coord: StorageCoordinator,
    router: Any,
    doc_ids: list[str],
) -> list[str]:
    if not doc_ids:
        return []

    with coord.db.connect() as conn:
        viewpoints = [
            dict(r)
            for r in conn.execute(
                """
                SELECT v.id, v.title, v.current_version, vv.statement, vv.conditions
                FROM viewpoints v
                JOIN viewpoint_versions vv
                  ON vv.viewpoint_id = v.id AND vv.version = v.current_version
                WHERE v.status = 'active'
                """
            ).fetchall()
        ]
    vp_summary = "\n".join(
        f"- {v['id']} (v{v['current_version']}): {v['statement']} [条件: {v['conditions']}]"
        for v in viewpoints
    ) or "(尚无已确认个人观点)"

    created_ids: list[str] = []
    for doc_id in doc_ids:
        with coord.db.connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if doc is None:
                continue
            version = int(doc["current_version"])
            blocks = conn.execute(
                "SELECT block_id, snippet FROM doc_blocks WHERE doc_id = ? AND version = ? ORDER BY start_line LIMIT 30",
                (doc_id, version),
            ).fetchall()

        evidence_text = "\n".join(
            f"[[{doc_id}@v{version}#{b['block_id']}]] {b['snippet']}" for b in blocks
        )
        prompt = (
            "评估以下新材料是否包含足以建立新观点、修订既有观点或提出可检验预测的实质证据。"
            "若无实质证据变化，必须返回 material_change=false（允许 0 提案）。\n\n"
            f"当前已确认观点：\n{vp_summary}\n\n"
            f"新材料《{doc['title']}》：\n{evidence_text}"
        )
        out = await router.complete_json(prompt, ProposalCheckOutput, model_alias="batch")
        if not out.material_change or not out.proposed_statement.strip():
            continue

        prop_id = new_id("prop_")
        now = _utc_now_iso()
        title = out.title.strip() or f"提案：{doc['title']}"
        rel_path = _unique_wiki_rel(coord, "wiki/proposals", "proposal", title, now)
        fm: dict[str, Any] = {
            "id": prop_id,
            "proposal_type": out.proposal_type,
            "status": "pending",
            "target_id": out.target_id,
            "title": title,
            "old_statement": out.old_statement,
            "proposed_statement": out.proposed_statement,
            "evidence_refs": out.evidence_refs,
            "applied_methods": out.applied_methods,
            "model_inference_steps": out.model_inference_steps,
            "strongest_counter": out.strongest_counter,
            "scope_conditions": out.scope_conditions,
            "verification_plan": out.verification_plan,
            "deadline": out.deadline,
            "confidence": out.confidence,
            "resulting_version": None,
        }
        cite_links = ", ".join(f"[[{ref}]]" for ref in out.evidence_refs)
        body = (
            f"# {title}\n\n"
            f"## 建议主张\n{out.proposed_statement}\n\n"
            f"## 适用条件\n{out.scope_conditions or '(未限定)'}\n\n"
            f"## 证据引文\n{cite_links or '(无)'}\n\n"
            f"## 最强反驳\n{out.strongest_counter or '(无)'}\n\n"
            f"## 验证计划\n{out.verification_plan or '(无)'}\n"
        )
        coord.save_wiki_page(
            rel_path,
            fm,
            body,
            validate_refs=bool(out.evidence_refs),
            log_event=("proposal_created", title),
        )
        with coord.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO proposals(
                    id, proposal_type, status, target_id, title, old_statement, proposed_statement,
                    evidence_refs_json, applied_methods_json, model_inference_steps,
                    strongest_counter, scope_conditions, verification_plan, rel_path, created_at, updated_at
                ) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prop_id,
                    out.proposal_type,
                    out.target_id,
                    title,
                    out.old_statement,
                    out.proposed_statement,
                    json.dumps(out.evidence_refs, ensure_ascii=False),
                    json.dumps(out.applied_methods, ensure_ascii=False),
                    out.model_inference_steps,
                    out.strongest_counter,
                    out.scope_conditions,
                    out.verification_plan,
                    rel_path,
                    now,
                    now,
                ),
            )
        created_ids.append(prop_id)

    if created_ids:
        coord.rebuild_index_md()
    return created_ids


def apply_proposal_action(
    coord: StorageCoordinator,
    prop_id: str,
    *,
    action: Literal["approve", "edit_approve", "needs_evidence", "defer", "reject"],
    edited_statement: str | None = None,
    edited_conditions: str | None = None,
    revision_reason: str = "",
) -> dict[str, Any]:
    with coord._thread_lock:
        with coord.db.connect() as conn:
            prop_row = conn.execute("SELECT * FROM proposals WHERE id = ?", (prop_id,)).fetchone()
        if prop_row is None:
            raise KeyError(f"Unknown proposal: {prop_id}")

        prop_rel = str(prop_row["rel_path"])
        prop_abs = coord.vault_dir / prop_rel
        parsed_prop = parse_markdown_file(prop_abs) if prop_abs.exists() else None
        prop_fm = dict(parsed_prop.frontmatter) if parsed_prop else {"id": prop_id, "title": prop_row["title"]}
        prop_body = parsed_prop.body if parsed_prop else ""
        now = _utc_now_iso()

        if action in {"needs_evidence", "defer", "reject"}:
            status_map = {"needs_evidence": "needs_evidence", "defer": "deferred", "reject": "rejected"}
            new_status = status_map[action]
            prop_fm["status"] = new_status
            coord.save_wiki_page(
                prop_rel,
                prop_fm,
                prop_body,
                validate_refs=False,
                log_event=(f"proposal_{new_status}", str(prop_row["title"])),
            )
            with coord.db.connect() as conn:
                conn.execute(
                    "UPDATE proposals SET status = ?, updated_at = ? WHERE id = ?",
                    (new_status, now, prop_id),
                )
            return {"proposal_id": prop_id, "status": new_status}

        # approve / edit_approve
        current_status = str(prop_row["status"] or "")
        if current_status in {"approved", "rejected"}:
            raise ValueError(f"Proposal {prop_id} is already {current_status}")

        statement = (edited_statement or str(prop_row["proposed_statement"])).strip()
        conditions = (
            edited_conditions
            if edited_conditions is not None
            else str(prop_row["scope_conditions"] or "")
        ).strip()
        raw_refs: list[str] = json.loads(str(prop_row["evidence_refs_json"] or "[]"))
        evidence_refs: list[str] = [_norm_ref(r) for r in raw_refs if _norm_ref(r)]
        proposal_type = str(prop_row["proposal_type"])
        target_id = str(prop_row["target_id"] or "").strip()
        resulting_version: int | None = None
        target_rel = ""

        if proposal_type == "revise_viewpoint":
            if not target_id:
                raise ValueError(f"revise_viewpoint proposal {prop_id} requires a non-empty target_id")
            target_rel = f"wiki/me/viewpoints/{target_id}.md"
            with coord.db.connect() as conn:
                vp_row = conn.execute("SELECT rel_path FROM viewpoints WHERE id = ?", (target_id,)).fetchone()
                if vp_row is not None and str(vp_row["rel_path"] or "").strip():
                    target_rel = str(vp_row["rel_path"])
            vp_abs = coord.vault_dir / target_rel
            if not vp_abs.exists():
                raise KeyError(f"Target viewpoint file missing: {target_rel}")
            parsed_vp = parse_markdown_file(vp_abs)
            vp_fm = dict(parsed_vp.frontmatter)
            versions = list(vp_fm.get("versions") or [])
            old_ver = int(vp_fm.get("current_version") or len(versions) or 1)
            new_ver = old_ver + 1
            versions.append(
                {
                    "version": new_ver,
                    "statement": statement,
                    "conditions": conditions,
                    "effective_from": _today_str(),
                    "supersedes_version": old_ver,
                    "revision_reason": revision_reason or f"Approved from proposal {prop_id}",
                    "trigger_proposal_id": prop_id,
                    "evidence_refs": evidence_refs,
                }
            )
            vp_fm["current_version"] = new_ver
            vp_fm["updated_at"] = now
            vp_fm["versions"] = versions
            cites = " ".join(f"[[{ref}]]" for ref in evidence_refs)
            new_section = (
                f"\n## v{new_ver} ({_today_str()})\n"
                f"- 主张：{statement}\n"
                f"- 适用条件：{conditions or '(无)'}\n"
                f"- 修订原因：{revision_reason or '(批准提案)'}\n"
                f"- 证据：{cites or '(无)'}\n"
            )
            coord.save_wiki_page(
                target_rel,
                vp_fm,
                parsed_vp.body.rstrip() + "\n" + new_section,
                validate_refs=bool(evidence_refs),
                log_event=("viewpoint_revised", f"{target_id} -> v{new_ver}"),
            )
            with coord.db.connect() as conn:
                conn.execute(
                    "UPDATE viewpoints SET current_version = ?, updated_at = ? WHERE id = ?",
                    (new_ver, now, target_id),
                )
                conn.execute(
                    """
                    INSERT INTO viewpoint_versions(
                        viewpoint_id, version, statement, conditions, effective_from,
                        supersedes_version, revision_reason, trigger_proposal_id, evidence_refs_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_id,
                        new_ver,
                        statement,
                        conditions,
                        _today_str(),
                        old_ver,
                        revision_reason,
                        prop_id,
                        json.dumps(evidence_refs, ensure_ascii=False),
                        now,
                    ),
                )
            resulting_version = new_ver

        elif proposal_type == "prediction_draft":
            pred_id = target_id or new_id("pred_")
            target_rel = _unique_wiki_rel(coord, "wiki/me/predictions", "prediction", str(prop_row["title"]), now)
            deadline = str(prop_fm.get("deadline") or _today_str())
            confidence = float(prop_fm.get("confidence") or 0.6)
            pred_fm = {
                "id": pred_id,
                "title": str(prop_row["title"]),
                "confidence": confidence,
                "conditions": conditions,
                "deadline": deadline,
                "resolution_rule": str(prop_row["verification_plan"] or ""),
                "review_status": "pending",
                "evidence_refs": evidence_refs,
            }
            cites = " ".join(f"[[{ref}]]" for ref in evidence_refs)
            coord.save_wiki_page(
                target_rel,
                pred_fm,
                f"# {prop_row['title']}\n\n{statement}\n\n证据：{cites or '(无)'}\n",
                validate_refs=bool(evidence_refs),
                log_event=("prediction_created", pred_id),
            )
            with coord.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO predictions(
                        id, title, statement, confidence, conditions, deadline,
                        resolution_rule, review_status, evidence_refs_json, rel_path, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        pred_id,
                        str(prop_row["title"]),
                        statement,
                        confidence,
                        conditions,
                        deadline,
                        str(prop_row["verification_plan"] or ""),
                        json.dumps(evidence_refs, ensure_ascii=False),
                        target_rel,
                        now,
                        now,
                    ),
                )
            target_id = pred_id
            resulting_version = 1

        elif proposal_type in {"methodology_patch", "worldview_patch"}:
            kind = "methodology" if proposal_type == "methodology_patch" else "worldview"
            target_rel = f"wiki/me/{kind}.md"
            add_profile_card(
                coord,
                kind,
                title=str(prop_row["title"]),
                detail=strip_citations(statement),
            )
            resulting_version = 1

        else:
            # new_viewpoint (default)
            vp_id = target_id or new_id("vp_")
            target_rel = _unique_wiki_rel(coord, "wiki/me/viewpoints", "viewpoint", str(prop_row["title"]), now)
            vp_fm = {
                "id": vp_id,
                "title": str(prop_row["title"]),
                "current_version": 1,
                "status": "active",
                "topic_ids": [],
                "updated_at": now,
                "versions": [
                    {
                        "version": 1,
                        "statement": statement,
                        "conditions": conditions,
                        "effective_from": _today_str(),
                        "trigger_proposal_id": prop_id,
                        "evidence_refs": evidence_refs,
                    }
                ],
            }
            cites = " ".join(f"[[{ref}]]" for ref in evidence_refs)
            coord.save_wiki_page(
                target_rel,
                vp_fm,
                f"# {prop_row['title']}\n\n## v1 ({_today_str()})\n- 主张：{statement}\n- 条件：{conditions or '(无)'}\n- 证据：{cites or '(无)'}\n",
                validate_refs=bool(evidence_refs),
                log_event=("viewpoint_created", vp_id),
            )
            with coord.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at)
                    VALUES (?, ?, 1, 'active', '[]', ?, ?, ?)
                    """,
                    (vp_id, str(prop_row["title"]), target_rel, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO viewpoint_versions(
                        viewpoint_id, version, statement, conditions, effective_from,
                        revision_reason, trigger_proposal_id, evidence_refs_json, created_at
                    ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vp_id,
                        statement,
                        conditions,
                        _today_str(),
                        revision_reason,
                        prop_id,
                        json.dumps(evidence_refs, ensure_ascii=False),
                        now,
                    ),
                )
            target_id = vp_id
            resulting_version = 1

        prop_fm["status"] = "approved"
        prop_fm["resulting_version"] = resulting_version
        coord.save_wiki_page(
            prop_rel,
            prop_fm,
            prop_body,
            validate_refs=False,
            log_event=("proposal_approved", f"{prop_id} -> {target_id}"),
        )
        with coord.db.connect() as conn:
            conn.execute(
                "UPDATE proposals SET status = 'approved', target_id = ?, resulting_version = ?, updated_at = ? WHERE id = ?",
                (target_id, resulting_version, now, prop_id),
            )
        coord.rebuild_index_md()
        return {
            "proposal_id": prop_id,
            "status": "approved",
            "target_id": target_id,
            "version": resulting_version,
            "rel_path": target_rel,
        }


def edit_viewpoint_directly(
    coord: StorageCoordinator,
    vp_id: str,
    *,
    new_statement: str,
    new_conditions: str,
    revision_reason: str = "",
) -> dict[str, Any]:
    with coord._thread_lock:
        rel_path = f"wiki/me/viewpoints/{vp_id}.md"
        with coord.db.connect() as conn:
            vp_row = conn.execute("SELECT rel_path FROM viewpoints WHERE id = ?", (vp_id,)).fetchone()
            if vp_row is not None and str(vp_row["rel_path"] or "").strip():
                rel_path = str(vp_row["rel_path"])
        abs_path = coord.vault_dir / rel_path
        if not abs_path.exists():
            raise KeyError(f"Unknown viewpoint: {vp_id}")
        parsed = parse_markdown_file(abs_path)
        fm = dict(parsed.frontmatter)
        versions = list(fm.get("versions") or [])
        old_ver = int(fm.get("current_version") or len(versions) or 1)
        new_ver = old_ver + 1
        now = _utc_now_iso()

        prev_refs = list(versions[-1].get("evidence_refs") or []) if versions else []
        versions.append(
            {
                "version": new_ver,
                "statement": new_statement.strip(),
                "conditions": new_conditions.strip(),
                "effective_from": _today_str(),
                "supersedes_version": old_ver,
                "revision_reason": revision_reason.strip() or "Direct user edit",
                "trigger_proposal_id": None,
                "evidence_refs": prev_refs,
            }
        )
        fm["current_version"] = new_ver
        fm["updated_at"] = now
        fm["versions"] = versions

        appended = (
            f"\n## v{new_ver} ({_today_str()})\n"
            f"- 主张：{new_statement.strip()}\n"
            f"- 适用条件：{new_conditions.strip() or '(无)'}\n"
            f"- 修订原因：{revision_reason.strip() or 'Direct user edit'}\n"
        )
        coord.save_wiki_page(
            rel_path,
            fm,
            parsed.body.rstrip() + "\n" + appended,
            validate_refs=False,
            log_event=("viewpoint_direct_edit", f"{vp_id} -> v{new_ver}"),
        )
        with coord.db.connect() as conn:
            conn.execute(
                "UPDATE viewpoints SET current_version = ?, updated_at = ? WHERE id = ?",
                (new_ver, now, vp_id),
            )
            conn.execute(
                """
                INSERT INTO viewpoint_versions(
                    viewpoint_id, version, statement, conditions, effective_from,
                    supersedes_version, revision_reason, trigger_proposal_id, evidence_refs_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    vp_id,
                    new_ver,
                    new_statement.strip(),
                    new_conditions.strip(),
                    _today_str(),
                    old_ver,
                    revision_reason.strip() or "Direct user edit",
                    json.dumps(prev_refs, ensure_ascii=False),
                    now,
                ),
            )
        return {"viewpoint_id": vp_id, "version": new_ver, "rel_path": rel_path}


def list_due_predictions(
    db: Database,
    as_of: date | None = None,
    *,
    timezone_name: str = "Asia/Shanghai",
) -> list[dict[str, Any]]:
    cutoff = (as_of or local_today(timezone_name)).isoformat()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM predictions
            WHERE review_status = 'pending' AND deadline <= ?
            ORDER BY deadline ASC
            """,
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def review_prediction(
    coord: StorageCoordinator,
    pred_id: str,
    *,
    outcome: str,
    actual_result: str,
    analysis: str,
    missing_data: str = "",
) -> dict[str, Any]:
    with coord._thread_lock:
        with coord.db.connect() as conn:
            row = conn.execute("SELECT * FROM predictions WHERE id = ?", (pred_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown prediction: {pred_id}")

        rel_path = str(row["rel_path"])
        abs_path = coord.vault_dir / rel_path
        parsed = parse_markdown_file(abs_path) if abs_path.exists() else None
        fm = dict(parsed.frontmatter) if parsed else {"id": pred_id, "title": row["title"]}
        body = parsed.body if parsed else ""
        now = _utc_now_iso()

        fm["review_status"] = "reviewed"
        fm["review_outcome"] = outcome
        fm["reviewed_at"] = now
        review_section = (
            f"\n## 复盘结论 ({_today_str()})\n"
            f"- 结果判定：{outcome}\n"
            f"- 实际结果：{actual_result}\n"
            f"- 复盘分析：{analysis}\n"
            + (f"- 缺失数据：{missing_data}\n" if missing_data else "")
        )
        coord.save_wiki_page(
            rel_path,
            fm,
            body.rstrip() + "\n" + review_section,
            validate_refs=False,
            log_event=("prediction_reviewed", f"{pred_id} ({outcome})"),
        )
        with coord.db.connect() as conn:
            conn.execute(
                """
                UPDATE predictions
                SET review_status = 'reviewed', review_outcome = ?, actual_result = ?,
                    analysis = ?, missing_data = ?, updated_at = ?
                WHERE id = ?
                """,
                (outcome, actual_result, analysis, missing_data, now, pred_id),
            )
        return {
            "prediction_id": pred_id,
            "review_status": "reviewed",
            "review_outcome": outcome,
            "actual_result": actual_result,
            "analysis": analysis,
            "missing_data": missing_data,
        }
