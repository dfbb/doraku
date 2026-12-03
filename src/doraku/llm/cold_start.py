from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ProgressCallback = Callable[[int, int, str], None]

import yaml
from pydantic import BaseModel, Field

from doraku.llm.router import LLMRouter
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import parse_markdown_file
from doraku.storage.profile_cards import (
    ProfileCard,
    parse_profile_cards_from_markdown,
    save_profile_cards,
    strip_citations,
)

_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
_STAGE_B_CONTEXT_BUDGET = 12000


class SelfMapExtract(BaseModel):
    methods: list[str] = Field(default_factory=list)
    worldview_points: list[str] = Field(default_factory=list)
    focus_topics: list[str] = Field(default_factory=list)


class ProfileCardOutput(BaseModel):
    title: str
    detail: str = ""


class PersonalCoreOutput(BaseModel):
    methodology_items: list[ProfileCardOutput] = Field(default_factory=list)
    worldview_items: list[ProfileCardOutput] = Field(default_factory=list)
    methodology_md: str = ""
    worldview_md: str = ""


class CurrentFocusOutput(BaseModel):
    focus_long_term: list[str] = Field(default_factory=list)
    focus_current: list[str] = Field(default_factory=list)
    focus_occasional: list[str] = Field(default_factory=list)
    focus_paused: list[str] = Field(default_factory=list)


class ColdStartSynthesisOutput(BaseModel):
    methodology_items: list[ProfileCardOutput] = Field(default_factory=list)
    worldview_items: list[ProfileCardOutput] = Field(default_factory=list)
    methodology_md: str = ""
    worldview_md: str = ""
    focus_long_term: list[str] = Field(default_factory=list)
    focus_current: list[str] = Field(default_factory=list)
    focus_occasional: list[str] = Field(default_factory=list)
    focus_paused: list[str] = Field(default_factory=list)


def _load_templates() -> dict[str, str]:
    return yaml.safe_load((_PROMPTS_DIR / "templates.yaml").read_text(encoding="utf-8"))


def _format_focus_markdown(out: CurrentFocusOutput | ColdStartSynthesisOutput) -> str:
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


def _starter_guidance(self_doc_count: int) -> str:
    if self_doc_count > 0:
        return (
            "检测到已上传个人访谈文稿，但尚未匹配到本人发言人姓名或别名。"
            "请在顶部保存你的姓名/别名后重新导入访谈，或直接在此手工编辑。"
        )
    return (
        "尚未导入个人文稿，可直接在此手工编辑，"
        "或上传个人演讲、采访、思考笔记（勾选本人表达）后重新运行冷启动自动归纳。"
    )


def _ensure_starter_core_drafts(coord: StorageCoordinator, *, self_doc_count: int) -> dict[str, Path]:
    """Create editable starter methodology/worldview drafts when no self-authored blocks exist."""
    guidance = _starter_guidance(self_doc_count)
    now_iso = datetime.now(timezone.utc).isoformat()
    core_defs = {
        "methodology": (
            "wiki/me/methodology.md",
            "我的方法论",
            f"# 我的方法论（初始草案）\n\n> {guidance}\n",
        ),
        "worldview": (
            "wiki/me/worldview.md",
            "我的世界观",
            f"# 我的世界观（初始草案）\n\n> {guidance}\n",
        ),
    }
    drafts: dict[str, Path] = {}
    for kind, (rel_path, title, body) in core_defs.items():
        abs_path = coord.vault_dir / rel_path
        if not abs_path.exists():
            coord.save_wiki_page(
                rel_path,
                {"id": f"me_{kind}", "title": title, "status": "draft", "starter": True, "generated_at": now_iso},
                body,
                validate_refs=False,
                log_event=("draft_init", kind),
            )
        drafts[kind] = abs_path
    coord.rebuild_index_md()
    return drafts


def _ensure_starter_focus_draft(coord: StorageCoordinator, *, self_doc_count: int) -> Path:
    """Create editable starter focus draft from available RSS/external clues, preserving manual edits."""
    abs_path = coord.vault_dir / "wiki/me/focus.md"
    if abs_path.exists():
        return abs_path

    with coord.db.connect() as conn:
        rss_names = [
            str(r["name"]).strip()
            for r in conn.execute(
                "SELECT name FROM sources WHERE plugin_id = 'rss' AND enabled = 1 ORDER BY name LIMIT 8"
            ).fetchall()
            if str(r["name"] or "").strip()
        ]
        recent_titles = [
            str(r["title"]).strip()
            for r in conn.execute(
                "SELECT title FROM documents WHERE is_self = 0 AND status = 'active' ORDER BY created_at DESC LIMIT 8"
            ).fetchall()
            if str(r["title"] or "").strip()
        ]
        rss_entry_titles = [
            str(r["title"]).strip()
            for r in conn.execute(
                "SELECT title FROM rss_entries WHERE status != 'dismissed' "
                "ORDER BY COALESCE(published_at, '') DESC, discovered_at DESC LIMIT 8"
            ).fetchall()
            if str(r["title"] or "").strip()
        ]

    focus_clues: list[str] = []
    for name in rss_names:
        if name not in focus_clues:
            focus_clues.append(f"订阅源：{name}")
    for title in recent_titles:
        if len(focus_clues) >= 8:
            break
        focus_clues.append(f"近期收藏参考：{title}")
    for title in rss_entry_titles:
        if len(focus_clues) >= 8:
            break
        focus_clues.append(f"近期订阅头条：{title}")

    guidance = _starter_guidance(self_doc_count)
    now_iso = datetime.now(timezone.utc).isoformat()
    body = (
        "# 我目前关注的问题\n\n"
        f"> {guidance}（下方线索仅来自已配置订阅源与外部收藏，非本人原话引用。）\n\n"
        "## long_term（长期核心关注）\n- _(请填写或导入个人文稿后自动归纳)_\n\n"
        "## current_focus（近期高优关注）\n"
        + ("\n".join(f"- {clue}" for clue in focus_clues) if focus_clues else "- _(请填写当前重点关注问题)_")
        + "\n\n## occasional（偶发跟踪）\n- _(暂无)_\n\n## paused（已暂停/冷处理）\n- _(暂无)_\n"
    )
    coord.save_wiki_page(
        "wiki/me/focus.md",
        {
            "id": "me_focus",
            "title": "我目前关注的问题",
            "status": "active_draft",
            "starter": True,
            "generated_at": now_iso,
        },
        body,
        validate_refs=False,
        log_event=("draft_init", "focus"),
    )
    coord.rebuild_index_md()
    return abs_path


def _ensure_starter_drafts(coord: StorageCoordinator, *, self_doc_count: int) -> dict[str, Path]:
    """Create editable starter drafts when no self-authored blocks exist yet, preserving manual edits."""
    drafts = _ensure_starter_core_drafts(coord, self_doc_count=self_doc_count)
    drafts["focus"] = _ensure_starter_focus_draft(coord, self_doc_count=self_doc_count)
    return drafts


def _query_self_blocks(coord: StorageCoordinator) -> tuple[list[Any], int]:
    with coord.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT d.id AS doc_id, d.current_version AS version, d.title, d.published_at,
                   b.block_id, b.snippet
            FROM documents d
            JOIN doc_blocks b
              ON b.doc_id = d.id AND b.version = d.current_version
            WHERE d.is_self = 1
              AND (
                b.speaker_role = 'self'
                OR (d.source_type != 'personal_interview' AND b.speaker_role IS NULL)
              )
            ORDER BY COALESCE(d.published_at, ''), d.id, b.start_line
            """
        ).fetchall()
        self_doc_count = int(conn.execute("SELECT COUNT(*) FROM documents WHERE is_self = 1").fetchone()[0])
    return rows, self_doc_count


async def _map_self_blocks(
    rows: list[Any],
    router: LLMRouter,
    templates: dict[str, str],
    *,
    on_progress: ProgressCallback | None = None,
    total_steps_offset: int = 0,
) -> tuple[list[str], list[str], list[str]]:
    formatted_lines = [
        f"[来源：{r['title']}] {r['snippet']}"
        for r in rows
    ]
    chunks = _chunk_lines(formatted_lines, max_chars=6000)
    total_chunks = len(chunks)
    total_steps = total_chunks + max(0, total_steps_offset)
    if on_progress is not None:
        on_progress(0, max(1, total_steps), f"分片提炼中 (0/{total_chunks})")

    sem = asyncio.Semaphore(4)
    completed_chunks = 0

    async def _map_chunk(chunk: str) -> SelfMapExtract:
        nonlocal completed_chunks
        async with sem:
            prompt = f"{templates['cold_start_map']}\n\n{chunk}"
            res = await router.complete_json(prompt, SelfMapExtract, model_alias="batch", max_tokens=16384)
            completed_chunks += 1
            if on_progress is not None:
                on_progress(
                    completed_chunks,
                    max(1, total_steps),
                    f"分片提炼中 ({completed_chunks}/{total_chunks})",
                )
            return res

    mapped_results = await asyncio.gather(*(_map_chunk(c) for c in chunks))
    all_methods: list[str] = []
    all_worldview: list[str] = []
    all_topics: list[str] = []
    for mapped in mapped_results:
        all_methods.extend(mapped.methods)
        all_worldview.extend(mapped.worldview_points)
        all_topics.extend(mapped.focus_topics)
    return all_methods, all_worldview, all_topics


def _to_profile_cards(
    kind: str,
    items: list[ProfileCardOutput],
    fallback_md: str,
) -> list[ProfileCard]:
    cards: list[ProfileCard] = []
    for idx, item in enumerate(items):
        clean_title = strip_citations(item.title)
        clean_detail = strip_citations(item.detail)
        if not clean_title:
            continue
        prefix = "meth" if kind == "methodology" else "wv"
        cards.append(ProfileCard(id=f"{prefix}_gen_{idx + 1}", title=clean_title, detail=clean_detail))
    if not cards and fallback_md.strip():
        cards = parse_profile_cards_from_markdown(kind, {}, strip_citations(fallback_md))
    return cards


def _save_core_drafts(
    coord: StorageCoordinator,
    *,
    methodology_items: list[ProfileCardOutput] | None = None,
    worldview_items: list[ProfileCardOutput] | None = None,
    methodology_md: str = "",
    worldview_md: str = "",
    now_iso: str = "",
) -> dict[str, Path]:
    meth_cards = _to_profile_cards("methodology", methodology_items or [], methodology_md)
    wv_cards = _to_profile_cards("worldview", worldview_items or [], worldview_md)
    save_profile_cards(
        coord,
        "methodology",
        meth_cards,
        status="draft",
        extra_frontmatter={"generated_at": now_iso or datetime.now(timezone.utc).isoformat()},
        log_event=("cold_start_draft", "我的方法论"),
    )
    save_profile_cards(
        coord,
        "worldview",
        wv_cards,
        status="draft",
        extra_frontmatter={"generated_at": now_iso or datetime.now(timezone.utc).isoformat()},
        log_event=("cold_start_draft", "我的世界观"),
    )
    return {
        "methodology": coord.vault_dir / "wiki/me/methodology.md",
        "worldview": coord.vault_dir / "wiki/me/worldview.md",
    }


def _save_focus_draft(
    coord: StorageCoordinator,
    out: CurrentFocusOutput | ColdStartSynthesisOutput,
    now_iso: str,
    *,
    generated_from: dict[str, Any] | None = None,
) -> Path:
    cards: list[ProfileCard] = []
    bucket_pairs = (
        ("long_term", out.focus_long_term),
        ("current_focus", out.focus_current),
        ("occasional", out.focus_occasional),
        ("paused", out.focus_paused),
    )
    seq = 1
    for bucket, entries in bucket_pairs:
        for raw in entries:
            clean = strip_citations(str(raw))
            if not clean:
                continue
            cards.append(ProfileCard(id=f"foc_gen_{seq}", title=clean, bucket=bucket))
            seq += 1

    extra: dict[str, Any] = {"generated_at": now_iso}
    if generated_from is not None:
        extra["generated_from"] = generated_from
    save_profile_cards(
        coord,
        "focus",
        cards,
        status="active_draft",
        extra_frontmatter=extra,
        log_event=("cold_start_draft", "我目前关注的问题"),
    )
    return coord.vault_dir / "wiki/me/focus.md"


async def synthesize_personal_core_drafts(
    coord: StorageCoordinator,
    router: LLMRouter,
    *,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Path]:
    """Stage A: synthesize methodology.md and worldview.md strictly from self-authored blocks."""
    rows, self_doc_count = _query_self_blocks(coord)
    if not rows:
        drafts = _ensure_starter_core_drafts(coord, self_doc_count=self_doc_count)
        if on_progress is not None:
            on_progress(1, 1, "已初始化方法论与世界观起步草案")
        return drafts

    templates = _load_templates()
    last_total_steps = 2
    last_done_steps = 0

    def _track(done: int, total: int, phase: str) -> None:
        nonlocal last_total_steps, last_done_steps
        last_done_steps = done
        last_total_steps = max(1, total)
        if on_progress is not None:
            on_progress(done, last_total_steps, phase)

    all_methods, all_worldview, _ = await _map_self_blocks(
        rows,
        router,
        templates,
        on_progress=_track,
        total_steps_offset=1,
    )
    if on_progress is not None:
        on_progress(last_done_steps, last_total_steps, "正在综合生成方法论与世界观草案")
    reduce_template = templates.get("cold_start_core_reduce") or templates["cold_start_reduce"]
    reduce_input = (
        f"{reduce_template}\n\n"
        "### 提取的方法论线索\n" + "\n".join(f"- {m}" for m in all_methods) + "\n\n"
        "### 提取的世界观线索\n" + "\n".join(f"- {w}" for w in all_worldview)
    )
    reduced = await router.complete_json(
        reduce_input,
        PersonalCoreOutput,
        model_alias="batch",
        max_tokens=32768,
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    drafts = _save_core_drafts(
        coord,
        methodology_items=reduced.methodology_items,
        worldview_items=reduced.worldview_items,
        methodology_md=reduced.methodology_md,
        worldview_md=reduced.worldview_md,
        now_iso=now_iso,
    )
    coord.rebuild_index_md()
    if on_progress is not None:
        on_progress(last_total_steps, last_total_steps, "方法论与世界观草案已生成")
    return drafts


def _read_personal_core_excerpts(coord: StorageCoordinator) -> list[str]:
    """Read condensed methodology/worldview excerpts, skipping untouched auto-starter placeholders."""
    excerpts: list[str] = []
    for rel_path, label in (
        ("wiki/me/methodology.md", "本人方法论摘要"),
        ("wiki/me/worldview.md", "本人世界观摘要"),
    ):
        abs_path = coord.vault_dir / rel_path
        if not abs_path.exists():
            continue
        parsed = parse_markdown_file(abs_path)
        body = parsed.body.strip()
        if not body:
            continue
        if parsed.frontmatter.get("starter") is True and "初始草案" in body:
            continue
        excerpts.append(f"#### {label}\n{body[:1100]}")
    return excerpts


def _append_budgeted_section(
    sections: list[str],
    header: str,
    lines: list[str],
    remaining: int,
) -> int:
    if not lines or remaining <= len(header) + 4:
        return remaining
    chosen: list[str] = [header]
    used = len(header) + 1
    for line in lines:
        entry = line[:420]
        cost = len(entry) + 1
        if used + cost > remaining:
            break
        chosen.append(entry)
        used += cost
    if len(chosen) > 1:
        sections.append("\n".join(chosen))
        return remaining - used - 2
    return remaining


def _build_stage_b_context(
    coord: StorageCoordinator,
) -> tuple[str, bool, dict[str, Any], int]:
    with coord.db.connect() as conn:
        self_doc_count = int(conn.execute("SELECT COUNT(*) FROM documents WHERE is_self = 1").fetchone()[0])
        rss_names = [
            str(r["name"]).strip()
            for r in conn.execute(
                "SELECT name FROM sources WHERE plugin_id = 'rss' AND enabled = 1 ORDER BY name LIMIT 30"
            ).fetchall()
            if str(r["name"] or "").strip()
        ]
        rss_headlines = [
            (str(r["source_name"] or "RSS").strip(), str(r["title"] or "").strip())
            for r in conn.execute(
                "SELECT source_name, title FROM rss_entries WHERE status != 'dismissed' "
                "ORDER BY COALESCE(published_at, '') DESC, discovered_at DESC LIMIT 30"
            ).fetchall()
            if str(r["title"] or "").strip()
        ]
        ext_rows = conn.execute(
            """
            SELECT d.id, d.title, d.source_type, d.current_version,
                   COALESCE(r.display_score, r.auto_score, 0) AS score,
                   COALESCE(
                       (SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1),
                       d.source_type
                   ) AS channel,
                   COALESCE(
                       (SELECT disc.collector_note FROM discoveries disc WHERE disc.doc_id = d.id AND disc.collector_note != '' ORDER BY disc.id ASC LIMIT 1),
                       ''
                   ) AS collector_note
            FROM documents d
            LEFT JOIN ratings r ON r.doc_id = d.id
            WHERE d.is_self = 0 AND d.status = 'active'
            ORDER BY score DESC, d.created_at DESC
            LIMIT 60
            """
        ).fetchall()
        ext_lines: list[str] = []
        for row in ext_rows:
            blks = conn.execute(
                "SELECT snippet FROM doc_blocks WHERE doc_id = ? AND version = ? ORDER BY start_line LIMIT 2",
                (row["id"], row["current_version"]),
            ).fetchall()
            excerpt = " ".join(str(b["snippet"]).strip() for b in blks if str(b["snippet"] or "").strip())[:180]
            note = f" | 收藏备注：{row['collector_note']}" if row["collector_note"] else ""
            snippet_part = f" | 摘要：{excerpt}" if excerpt else ""
            ext_lines.append(f"- [{row['channel']}] {row['title']}{note}{snippet_part}")

    personal_excerpts = _read_personal_core_excerpts(coord)
    has_external = bool(ext_lines or rss_names or rss_headlines)
    has_personal = bool(personal_excerpts)

    if not has_external and not has_personal:
        return "", False, {}, self_doc_count

    sections: list[str] = []
    remaining = _STAGE_B_CONTEXT_BUDGET
    if personal_excerpts:
        remaining = _append_budgeted_section(
            sections,
            "### 本人方法论与世界观背景（仅作视角锚点，非近期外部输入）",
            personal_excerpts,
            min(remaining, 2500),
        )
        # Restore unused portion of total budget after capping personal anchor at 2500
        remaining = _STAGE_B_CONTEXT_BUDGET - sum(len(s) + 2 for s in sections)

    if rss_names:
        rss_src_lines = [f"- {name}" for name in rss_names]
        remaining = _append_budgeted_section(
            sections,
            "### 已启用的 RSS 订阅源",
            rss_src_lines,
            min(remaining, 1200),
        )
        remaining = _STAGE_B_CONTEXT_BUDGET - sum(len(s) + 2 for s in sections)

    if rss_headlines:
        headline_lines = [f"- [{src}] {title}" for src, title in rss_headlines]
        remaining = _append_budgeted_section(
            sections,
            "### 近期 RSS 订阅头条线索",
            headline_lines,
            min(remaining, 1800),
        )
        remaining = _STAGE_B_CONTEXT_BUDGET - sum(len(s) + 2 for s in sections)

    if ext_lines:
        _append_budgeted_section(
            sections,
            "### 近期抓取入库的外部材料（按评分与时间排序）",
            ext_lines,
            remaining,
        )

    if not sections:
        return "", False, {}, self_doc_count

    context = "\n\n".join(sections)[:_STAGE_B_CONTEXT_BUDGET]
    stats = {
        "external_docs": len(ext_lines),
        "rss_sources": len(rss_names),
        "rss_entries": len(rss_headlines),
        "has_personal_core": bool(personal_excerpts),
    }
    return context, True, stats, self_doc_count


async def synthesize_current_focus_draft(
    coord: StorageCoordinator,
    router: LLMRouter,
) -> Path:
    """Stage B: synthesize wiki/me/focus.md from crawled external media, RSS sources, and personal core context."""
    context, has_signal, stats, self_doc_count = _build_stage_b_context(coord)
    if not has_signal:
        return _ensure_starter_focus_draft(coord, self_doc_count=self_doc_count)

    templates = _load_templates()
    focus_template = templates.get("cold_start_focus") or templates["cold_start_reduce"]
    prompt = f"{focus_template}\n\n{context}"
    out = await router.complete_json(
        prompt,
        CurrentFocusOutput,
        model_alias="batch",
        max_tokens=16384,
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    focus_path = _save_focus_draft(coord, out, now_iso, generated_from=stats)
    coord.rebuild_index_md()
    return focus_path


async def run_cold_start_synthesis(
    coord: StorageCoordinator,
    router: LLMRouter,
) -> dict[str, Path]:
    """Synthesize methodology, worldview, and focus drafts (backward-compatible facade).

    Never raises when zero self-authored blocks exist; generates editable starter drafts instead.
    """
    rows, self_doc_count = _query_self_blocks(coord)
    if not rows:
        return _ensure_starter_drafts(coord, self_doc_count=self_doc_count)

    templates = _load_templates()
    all_methods, all_worldview, all_topics = await _map_self_blocks(rows, router, templates)
    reduce_input = (
        f"{templates['cold_start_reduce']}\n\n"
        "### 提取的方法论线索\n" + "\n".join(f"- {m}" for m in all_methods) + "\n\n"
        "### 提取的世界观线索\n" + "\n".join(f"- {w}" for w in all_worldview) + "\n\n"
        "### 提取的关注主题\n" + "\n".join(f"- {t}" for t in all_topics)
    )
    reduced = await router.complete_json(
        reduce_input,
        ColdStartSynthesisOutput,
        model_alias="batch",
        max_tokens=32768,
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    drafts = _save_core_drafts(
        coord,
        methodology_items=reduced.methodology_items,
        worldview_items=reduced.worldview_items,
        methodology_md=reduced.methodology_md,
        worldview_md=reduced.worldview_md,
        now_iso=now_iso,
    )
    drafts["focus"] = _save_focus_draft(coord, reduced, now_iso)
    coord.rebuild_index_md()
    return drafts


def confirm_cold_start_drafts(
    coord: StorageCoordinator,
    *,
    methodology_body: str | None = None,
    worldview_body: str | None = None,
    focus_body: str | None = None,
) -> dict[str, Path]:
    now_iso = datetime.now(timezone.utc).isoformat()
    targets: list[tuple[str, str, str | None, bool]] = [
        ("methodology", "wiki/me/methodology.md", methodology_body, False),
        ("worldview", "wiki/me/worldview.md", worldview_body, False),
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
        fm.pop("starter", None)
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
