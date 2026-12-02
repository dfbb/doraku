from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import parse_markdown_file

SearchPlatform = Literal["github", "arxiv", "x"]
_VALID_PLATFORMS: tuple[SearchPlatform, ...] = ("github", "arxiv", "x")
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.+)$")


@dataclass(slots=True)
class SearchQueryPlan:
    platform: SearchPlatform
    query: str
    intent: str
    target_ref: str = ""
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _SearchQueryItem(BaseModel):
    platform: SearchPlatform
    query: str
    intent: str = "explore"
    target_ref: str = ""
    rationale: str = ""


class _SearchPlanEnvelope(BaseModel):
    queries: list[_SearchQueryItem] = Field(default_factory=list)


def _extract_focus_topics(coord: StorageCoordinator) -> list[str]:
    focus_path = coord.vault_dir / "wiki" / "me" / "focus.md"
    if not focus_path.exists():
        return []
    body = parse_markdown_file(focus_path).body
    topics: list[str] = []
    for line in body.splitlines():
        m = _BULLET_RE.match(line)
        if m:
            item = m.group(1).strip()
            if item:
                topics.append(item[:120])
    return topics[:8]


def _load_active_viewpoints(coord: StorageCoordinator) -> list[dict[str, str]]:
    with coord.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT v.id, v.title, vv.statement, vv.conditions
            FROM viewpoints v
            JOIN viewpoint_versions vv
              ON vv.viewpoint_id = v.id AND vv.version = v.current_version
            WHERE v.status = 'active'
            ORDER BY v.updated_at DESC
            LIMIT 6
            """
        ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "statement": str(r["statement"]),
            "conditions": str(r["conditions"] or ""),
        }
        for r in rows
    ]


def _load_pending_predictions(coord: StorageCoordinator) -> list[dict[str, str]]:
    with coord.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, title, statement, metrics, deadline
            FROM predictions
            WHERE review_status = 'pending'
            ORDER BY deadline ASC
            LIMIT 6
            """
        ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "statement": str(r["statement"]),
            "metrics": str(r["metrics"] or ""),
            "deadline": str(r["deadline"] or ""),
        }
        for r in rows
    ]


def _deterministic_fallback_plans(
    topics: list[str],
    viewpoints: list[dict[str, str]],
    predictions: list[dict[str, str]],
    platforms: list[SearchPlatform],
    max_queries: int,
) -> list[SearchQueryPlan]:
    plans: list[SearchQueryPlan] = []
    idx = 0

    def next_plat(preferred: SearchPlatform | None = None) -> SearchPlatform:
        nonlocal idx
        if preferred and preferred in platforms:
            return preferred
        p = platforms[idx % len(platforms)]
        idx += 1
        return p

    for topic in topics[:3]:
        plans.append(
            SearchQueryPlan(
                platform=next_plat("github"),
                query=topic,
                intent="explore",
                target_ref=f"focus:{topic[:60]}",
                rationale=f"Explore latest work on focus topic: {topic[:60]}",
            )
        )
    for vp in viewpoints[:3]:
        plans.append(
            SearchQueryPlan(
                platform=next_plat("arxiv"),
                query=f"{vp['title']} failure case counter-evidence benchmark",
                intent="counter_evidence",
                target_ref=vp["id"],
                rationale=f"Seek counter-evidence and failure cases for {vp['id']}",
            )
        )
    for pred in predictions[:3]:
        plans.append(
            SearchQueryPlan(
                platform=next_plat("x"),
                query=f"{pred['title']} {pred['metrics']}".strip(),
                intent="prediction_check",
                target_ref=pred["id"],
                rationale=f"Track observable metrics for pending prediction {pred['id']}",
            )
        )
    return plans[:max_queries]


async def generate_active_search_queries(
    coord: StorageCoordinator,
    llm_router: Any,
    *,
    platforms: list[str] | None = None,
    max_queries: int = 9,
) -> list[SearchQueryPlan]:
    allowed: list[SearchPlatform] = [
        p  # type: ignore[misc]
        for p in (platforms or list(_VALID_PLATFORMS))
        if p in _VALID_PLATFORMS
    ] or list(_VALID_PLATFORMS)

    topics = _extract_focus_topics(coord)
    viewpoints = _load_active_viewpoints(coord)
    predictions = _load_pending_predictions(coord)

    if not topics and not viewpoints and not predictions:
        return []

    if llm_router is not None:
        prompt = (
            "Generate focused active search queries across the allowed platforms "
            f"{allowed} (at most {max_queries} queries total).\n"
            "Rules:\n"
            "- For focus topics, generate exploration queries (intent='explore').\n"
            "- For active viewpoints, explicitly include counter-evidence, failure cases, or independent replication queries "
            "(intent='counter_evidence' | 'failure_case' | 'replication') with target_ref set to the viewpoint id.\n"
            "- For pending predictions, include verification/metric queries (intent='prediction_check') with target_ref set to the prediction id.\n"
            "- Keep queries concise and effective for search APIs.\n\n"
            f"Focus topics:\n{topics}\n\n"
            f"Active viewpoints:\n{viewpoints}\n\n"
            f"Pending predictions:\n{predictions}\n"
        )
        try:
            env = await llm_router.complete_json(prompt, _SearchPlanEnvelope, model_alias="batch", max_tokens=4096)
            plans: list[SearchQueryPlan] = []
            seen: set[tuple[str, str]] = set()
            for item in env.queries:
                if item.platform not in allowed:
                    continue
                q = item.query.strip()
                if not q:
                    continue
                key = (item.platform, q.lower())
                if key in seen:
                    continue
                seen.add(key)
                plans.append(
                    SearchQueryPlan(
                        platform=item.platform,
                        query=q,
                        intent=item.intent.strip() or "explore",
                        target_ref=item.target_ref.strip(),
                        rationale=item.rationale.strip(),
                    )
                )
            if plans:
                return plans[:max_queries]
        except Exception:
            pass

    return _deterministic_fallback_plans(topics, viewpoints, predictions, allowed, max_queries)
