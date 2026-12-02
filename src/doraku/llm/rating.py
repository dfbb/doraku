from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from doraku.llm.router import LLMRouter
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import atomic_write_text, dump_markdown, parse_markdown_file

_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
_VALID_STANCES = frozenset({"unmarked", "agree", "disagree", "nuanced"})


class RatingOutput(BaseModel):
    score: int = Field(..., ge=1, le=5)
    reason: str
    validity_period: str = ""


class ScreenBatchOutput(BaseModel):
    selected_ids: list[str] = Field(default_factory=list)


RssScreenOutput = ScreenBatchOutput


async def screen_rss_items(
    items: list[Any],
    router: Any,
    focus_text: str,
    *,
    batch_size: int = 15,
    max_selected: int = 40,
) -> list[Any]:
    """Screen raw RSS ItemRef candidates in memory BEFORE ingesting full articles."""
    if not items:
        return []
    templates = _load_templates()
    selected: list[Any] = []
    seen: set[str] = set()
    step = max(1, batch_size)

    for start in range(0, len(items), step):
        batch = items[start : start + step]
        by_id = {str(it.external_id): it for it in batch}
        items_text = "\n".join(
            f"- {it.external_id} | {it.title} | {str(it.summary or '')[:180]}"
            for it in batch
        )
        prompt = templates["screen_rss"].format(
            focus_text=focus_text or "通用科技与产业研究",
            items_text=items_text,
        )
        out = await router.complete_json(prompt, RssScreenOutput, model_alias="batch")
        for ext_id in out.selected_ids:
            if ext_id in by_id and ext_id not in seen:
                seen.add(ext_id)
                selected.append(by_id[ext_id])
                if len(selected) >= max_selected:
                    return selected
    return selected


def _load_profiles() -> dict[str, Any]:
    return yaml.safe_load((_PROMPTS_DIR / "profiles.yaml").read_text(encoding="utf-8"))


def _load_templates() -> dict[str, str]:
    return yaml.safe_load((_PROMPTS_DIR / "templates.yaml").read_text(encoding="utf-8"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sync_rating_to_markdown(
    coord: StorageCoordinator,
    doc_id: str,
    rating_dict: dict[str, Any],
    stance: str,
) -> None:
    with coord._thread_lock:
        with coord.db.connect() as conn:
            row = conn.execute("SELECT rel_path FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if not row:
            return
        rel_path = str(row["rel_path"])
        abs_path = coord.vault_dir / rel_path
        if not abs_path.exists():
            return
        parsed = parse_markdown_file(abs_path)
        fm = dict(parsed.frontmatter)
        fm["rating"] = {
            "auto_score": rating_dict["auto_score"],
            "auto_reason": rating_dict["auto_reason"],
            "manual_score": rating_dict["manual_score"],
            "display_score": rating_dict["display_score"],
            "rated_at": rating_dict["rated_at"],
        }
        fm["stance"] = stance
        rendered = dump_markdown(fm, parsed.body)
        sha = atomic_write_text(abs_path, rendered)
        coord._record_sync_stamp(rel_path, abs_path, sha, rendered)


async def screen_rss_batch(
    db: Database,
    router: LLMRouter,
    focus_text: str,
    *,
    batch_size: int = 15,
    max_selected: int = 40,
    pool_limit: int = 300,
) -> list[str]:
    templates = _load_templates()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT d.id, d.title, d.published_at,
                   COALESCE((SELECT b.snippet FROM doc_blocks b
                             WHERE b.doc_id = d.id AND b.version = d.current_version
                             ORDER BY b.start_line LIMIT 1), '') AS lead_snippet
            FROM documents d
            LEFT JOIN ratings r ON r.doc_id = d.id
            WHERE d.source_type = 'rss' AND r.doc_id IS NULL
            ORDER BY COALESCE(d.published_at, d.created_at) DESC
            LIMIT ?
            """,
            (pool_limit,),
        ).fetchall()

    if not rows:
        return []

    selected: list[str] = []
    seen: set[str] = set()
    step = max(1, batch_size)

    for start in range(0, len(rows), step):
        batch = rows[start : start + step]
        batch_ids = {str(r["id"]) for r in batch}
        items_text = "\n".join(
            f"- {r['id']} | {r['title']} | {str(r['lead_snippet'])[:180]}"
            for r in batch
        )
        prompt = templates["screen_rss"].format(
            focus_text=focus_text or "通用科技与产业研究",
            items_text=items_text,
        )
        out = await router.complete_json(prompt, ScreenBatchOutput, model_alias="batch")
        for doc_id in out.selected_ids:
            if doc_id in batch_ids and doc_id not in seen:
                seen.add(doc_id)
                selected.append(doc_id)
                if len(selected) >= max_selected:
                    return selected

    return selected


async def rate_document(
    coord: StorageCoordinator,
    router: LLMRouter,
    doc_id: str,
) -> dict[str, Any]:
    profiles_cfg = _load_profiles()
    templates = _load_templates()

    with coord.db.connect() as conn:
        doc_row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc_row is None:
            raise KeyError(f"Unknown document: {doc_id}")
        existing_rating = conn.execute("SELECT * FROM ratings WHERE doc_id = ?", (doc_id,)).fetchone()

    abs_path = coord.vault_dir / str(doc_row["rel_path"])
    body = parse_markdown_file(abs_path).body if abs_path.exists() else ""
    source_type = str(doc_row["source_type"])
    profile_key = profiles_cfg["source_type_to_profile"].get(source_type, "news_analysis")
    profile = profiles_cfg["profiles"][profile_key]
    anchors = "; ".join(f"{k}星={v}" for k, v in profiles_cfg["star_anchors"].items())

    prompt = templates["rate_document"].format(
        profile_label=profile["label"],
        profile_criteria=profile["criteria"],
        star_anchors=anchors,
        title=doc_row["title"],
        author=doc_row["author"] or "未知",
        source_type=source_type,
        body_excerpt=body[:6000],
    )
    out = await router.complete_json(prompt, RatingOutput, model_alias="batch")
    now = _utc_now_iso()

    manual_score = existing_rating["manual_score"] if existing_rating is not None else None
    stance = str(existing_rating["stance"]) if existing_rating is not None else "unmarked"
    display_score = manual_score if manual_score is not None else out.score

    with coord.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO ratings(
                doc_id, auto_score, auto_reason, profile_name,
                manual_score, display_score, stance, rated_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                auto_score = excluded.auto_score,
                auto_reason = excluded.auto_reason,
                profile_name = excluded.profile_name,
                display_score = COALESCE(ratings.manual_score, excluded.auto_score),
                rated_at = excluded.rated_at,
                updated_at = excluded.updated_at
            """,
            (doc_id, out.score, out.reason, profile_key, manual_score, display_score, stance, now, now),
        )
        if out.validity_period:
            conn.execute(
                "UPDATE documents SET validity_period = ?, updated_at = ? WHERE id = ?",
                (out.validity_period, now, doc_id),
            )

    result = {
        "doc_id": doc_id,
        "auto_score": out.score,
        "auto_reason": out.reason,
        "profile_name": profile_key,
        "manual_score": manual_score,
        "display_score": display_score,
        "stance": stance,
        "rated_at": now,
    }
    _sync_rating_to_markdown(coord, doc_id, result, stance)
    return result


def set_manual_rating(coord: StorageCoordinator, doc_id: str, score: int) -> dict[str, Any]:
    if not (1 <= score <= 5):
        raise ValueError("Manual rating score must be between 1 and 5")
    now = _utc_now_iso()
    with coord.db.connect() as conn:
        doc_row = conn.execute("SELECT id FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc_row is None:
            raise KeyError(f"Unknown document: {doc_id}")
        existing = conn.execute("SELECT * FROM ratings WHERE doc_id = ?", (doc_id,)).fetchone()
        auto_score = existing["auto_score"] if existing is not None else None
        auto_reason = str(existing["auto_reason"]) if existing is not None else ""
        profile_name = str(existing["profile_name"]) if existing is not None else ""
        stance = str(existing["stance"]) if existing is not None else "unmarked"
        rated_at = existing["rated_at"] if existing is not None else now

        conn.execute(
            """
            INSERT INTO ratings(
                doc_id, auto_score, auto_reason, profile_name,
                manual_score, display_score, stance, rated_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                manual_score = excluded.manual_score,
                display_score = excluded.manual_score,
                updated_at = excluded.updated_at
            """,
            (doc_id, auto_score, auto_reason, profile_name, score, score, stance, rated_at, now),
        )

    result = {
        "doc_id": doc_id,
        "auto_score": auto_score,
        "auto_reason": auto_reason,
        "profile_name": profile_name,
        "manual_score": score,
        "display_score": score,
        "stance": stance,
        "rated_at": rated_at,
    }
    _sync_rating_to_markdown(coord, doc_id, result, stance)
    return result


def set_stance(coord: StorageCoordinator, doc_id: str, stance: str) -> dict[str, Any]:
    if stance not in _VALID_STANCES:
        raise ValueError(f"Invalid stance: {stance}. Must be one of {sorted(_VALID_STANCES)}")
    now = _utc_now_iso()
    with coord.db.connect() as conn:
        doc_row = conn.execute("SELECT id FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc_row is None:
            raise KeyError(f"Unknown document: {doc_id}")
        existing = conn.execute("SELECT * FROM ratings WHERE doc_id = ?", (doc_id,)).fetchone()
        auto_score = existing["auto_score"] if existing is not None else None
        auto_reason = str(existing["auto_reason"]) if existing is not None else ""
        profile_name = str(existing["profile_name"]) if existing is not None else ""
        manual_score = existing["manual_score"] if existing is not None else None
        display_score = manual_score if manual_score is not None else auto_score
        rated_at = existing["rated_at"] if existing is not None else None

        conn.execute(
            """
            INSERT INTO ratings(
                doc_id, auto_score, auto_reason, profile_name,
                manual_score, display_score, stance, rated_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                stance = excluded.stance,
                updated_at = excluded.updated_at
            """,
            (doc_id, auto_score, auto_reason, profile_name, manual_score, display_score, stance, rated_at, now),
        )

    result = {
        "doc_id": doc_id,
        "auto_score": auto_score,
        "auto_reason": auto_reason,
        "profile_name": profile_name,
        "manual_score": manual_score,
        "display_score": display_score,
        "stance": stance,
        "rated_at": rated_at,
    }
    _sync_rating_to_markdown(coord, doc_id, result, stance)
    return result
