from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from doraku.llm.router import LLMRouter
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import parse_markdown_file

_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


class SelfMapExtract(BaseModel):
    methods: list[str] = Field(default_factory=list)
    worldview_points: list[str] = Field(default_factory=list)
    focus_topics: list[str] = Field(default_factory=list)


class ColdStartSynthesisOutput(BaseModel):
    methodology_md: str
    worldview_md: str
    focus_long_term: list[str] = Field(default_factory=list)
    focus_current: list[str] = Field(default_factory=list)
    focus_occasional: list[str] = Field(default_factory=list)
    focus_paused: list[str] = Field(default_factory=list)


def _load_templates() -> dict[str, str]:
    return yaml.safe_load((_PROMPTS_DIR / "templates.yaml").read_text(encoding="utf-8"))


def _format_focus_markdown(out: ColdStartSynthesisOutput) -> str:
    def _bullets(items: list[str]) -> str:
        return "\n".join(f"- {item}" for item in items) if items else "- _(暂无)_"

    return (
        "# 我目前关注的问题\n\n"
        "## long_term（长期核心关注）\n"
        f"{_bullets(out.focus_long_term)}\n\n"
        "## current_focus（近期高优关注）\n"
        f"{_bullets(out.focus_current)}\n\n"
        "## occasional（偶发跟踪）\n"
        f"{_bullets(out.focus_occasional)}\n\n"
        "## paused（已暂停/冷处理）\n"
        f"{_bullets(out.focus_paused)}\n"
    )


def _chunk_lines(lines: list[str], max_chars: int = 6000) -> list[str]:
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for line in lines:
        if buf and size + len(line) + 1 > max_chars:
            chunks.append("\n".join(buf))
            buf = []
            size = 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


async def run_cold_start_synthesis(
    coord: StorageCoordinator,
    router: LLMRouter,
) -> dict[str, Path]:
    """Synthesize methodology, worldview, and focus drafts strictly from is_self + speaker_role='self' blocks."""
    templates = _load_templates()
    with coord.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT d.id AS doc_id, d.current_version AS version, d.title, d.published_at,
                   b.block_id, b.snippet
            FROM documents d
            JOIN doc_blocks b
              ON b.doc_id = d.id AND b.version = d.current_version
            WHERE d.is_self = 1
              AND b.speaker_role = 'self'
            ORDER BY COALESCE(d.published_at, ''), d.id, b.start_line
            """
        ).fetchall()

    if not rows:
        raise ValueError("No self-authored blocks (is_self=1, speaker_role='self') found for cold start.")

    formatted_lines = [
        f"[[{r['doc_id']}@v{r['version']}#{r['block_id']}]] ({r['title']}): {r['snippet']}"
        for r in rows
    ]
    chunks = _chunk_lines(formatted_lines, max_chars=6000)

    sem = asyncio.Semaphore(4)

    async def _map_chunk(chunk: str) -> SelfMapExtract:
        async with sem:
            prompt = f"{templates['cold_start_map']}\n\n{chunk}"
            return await router.complete_json(prompt, SelfMapExtract, model_alias="batch", max_tokens=16384)

    mapped_results = await asyncio.gather(*(_map_chunk(c) for c in chunks))
    all_methods: list[str] = []
    all_worldview: list[str] = []
    all_topics: list[str] = []
    for mapped in mapped_results:
        all_methods.extend(mapped.methods)
        all_worldview.extend(mapped.worldview_points)
        all_topics.extend(mapped.focus_topics)

    reduce_input = (
        f"{templates['cold_start_reduce']}\n\n"
        f"### 提取的方法论线索\n" + "\n".join(f"- {m}" for m in all_methods) + "\n\n"
        f"### 提取的世界观线索\n" + "\n".join(f"- {w}" for w in all_worldview) + "\n\n"
        f"### 提取的关注主题\n" + "\n".join(f"- {t}" for t in all_topics)
    )
    reduced = await router.complete_json(
        reduce_input,
        ColdStartSynthesisOutput,
        model_alias="batch",
        max_tokens=32768,
    )
    now_iso = datetime.now(timezone.utc).isoformat()

    meth_path = coord.save_wiki_page(
        "wiki/me/methodology.md",
        {
            "id": "me_methodology",
            "title": "我的方法论",
            "status": "draft",
            "generated_at": now_iso,
        },
        reduced.methodology_md,
        validate_refs=True,
        log_event=("cold_start_draft", "我的方法论"),
    )
    wv_path = coord.save_wiki_page(
        "wiki/me/worldview.md",
        {
            "id": "me_worldview",
            "title": "我的世界观",
            "status": "draft",
            "generated_at": now_iso,
        },
        reduced.worldview_md,
        validate_refs=True,
        log_event=("cold_start_draft", "我的世界观"),
    )
    focus_path = coord.save_wiki_page(
        "wiki/me/focus.md",
        {
            "id": "me_focus",
            "title": "我目前关注的问题",
            "status": "active_draft",
            "generated_at": now_iso,
            "buckets": {
                "long_term": reduced.focus_long_term,
                "current_focus": reduced.focus_current,
                "occasional": reduced.focus_occasional,
                "paused": reduced.focus_paused,
            },
        },
        _format_focus_markdown(reduced),
        validate_refs=False,
        log_event=("cold_start_draft", "我目前关注的问题"),
    )
    coord.rebuild_index_md()
    return {
        "methodology": meth_path,
        "worldview": wv_path,
        "focus": focus_path,
    }


def confirm_cold_start_drafts(
    coord: StorageCoordinator,
    *,
    methodology_body: str | None = None,
    worldview_body: str | None = None,
    focus_body: str | None = None,
) -> dict[str, Path]:
    now_iso = datetime.now(timezone.utc).isoformat()
    targets: list[tuple[str, str, str | None, bool]] = [
        ("methodology", "wiki/me/methodology.md", methodology_body, True),
        ("worldview", "wiki/me/worldview.md", worldview_body, True),
        ("focus", "wiki/me/focus.md", focus_body, False),
    ]
    out: dict[str, Path] = {}
    for key, rel_path, override_body, validate_refs in targets:
        abs_path = coord.vault_dir / rel_path
        if not abs_path.exists():
            continue
        parsed = parse_markdown_file(abs_path)
        fm: dict[str, Any] = dict(parsed.frontmatter)
        fm["status"] = "confirmed"
        fm["confirmed_at"] = now_iso
        body = override_body if override_body is not None else parsed.body
        out[key] = coord.save_wiki_page(
            rel_path,
            fm,
            body,
            validate_refs=validate_refs,
            log_event=("cold_start_confirm", str(fm.get("title") or key)),
        )
    coord.rebuild_index_md()
    return out
