from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from doraku.storage.coordinator import StorageCoordinator, format_vault_filename
from doraku.storage.markdown import parse_markdown_file

_TOPIC_SLUG_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff_\-]+")


class DocumentExtractOutput(BaseModel):
    topics: list[str] = Field(default_factory=list)
    key_facts: list[str] = Field(default_factory=list)
    summary: str = ""


class TopicCompileOutput(BaseModel):
    title: str
    body_md: str


def _safe_topic_slug(topic: str) -> str:
    cleaned = _TOPIC_SLUG_RE.sub("_", topic.strip()).strip("_").lower()
    return cleaned or "general"


def _resolve_model_name(router: Any) -> str:
    if hasattr(router, "resolve_endpoint"):
        try:
            return str(router.resolve_endpoint("batch").llm_model)
        except Exception:
            pass
    return "batch"


async def extract_single_document(
    coord: StorageCoordinator,
    router: Any,
    doc_id: str,
    *,
    prompt_ver: str = "v1",
) -> dict[str, Any]:
    """Extract topics and cited key facts for one document, reusing extraction_snapshots on hash hit."""
    model_name = _resolve_model_name(router)
    with coord.db.connect() as conn:
        doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc is None:
            return {
                "doc_id": doc_id,
                "missing": True,
                "reused": False,
                "topics": [],
                "affected_topics": [],
            }
        doc_hash = str(doc["content_hash"])
        version = int(doc["current_version"])
        cached = conn.execute(
            """
            SELECT extracted_json FROM extraction_snapshots
            WHERE doc_hash = ? AND prompt_ver = ? AND model = ?
            LIMIT 1
            """,
            (doc_hash, prompt_ver, model_name),
        ).fetchone()

    if cached is not None:
        data = json.loads(str(cached["extracted_json"]))
        compiled_topics = set(data.get("compiled_topics") or [])
        norm_topics = [_safe_topic_slug(str(t)) for t in (data.get("topics") or [])]
        affected_topics: list[str] = []
        with coord.db.connect() as conn:
            existing_topic_pages = {
                str(r["page_id"]): str(r["rel_path"])
                for r in conn.execute("SELECT page_id, rel_path FROM wiki_pages WHERE page_type = 'topic'").fetchall()
            }
        for slug in norm_topics:
            db_rel = existing_topic_pages.get(f"topic_{slug}")
            exists_on_disk = (coord.vault_dir / "wiki" / "topics" / f"{slug}.md").exists() or (
                bool(db_rel) and (coord.vault_dir / db_rel).exists()
            )
            if slug not in compiled_topics or not exists_on_disk:
                if slug not in affected_topics:
                    affected_topics.append(slug)
        return {
            "doc_id": doc_id,
            "missing": False,
            "reused": True,
            "topics": norm_topics,
            "affected_topics": affected_topics,
        }

    abs_path = coord.vault_dir / str(doc["rel_path"])
    body = parse_markdown_file(abs_path).body if abs_path.exists() else ""
    with coord.db.connect() as conn:
        blocks = conn.execute(
            """
            SELECT block_id, snippet FROM doc_blocks
            WHERE doc_id = ? AND version = ?
            ORDER BY start_line
            LIMIT 40
            """,
            (doc_id, version),
        ).fetchall()

    block_lines = "\n".join(
        f"[[{doc_id}@v{version}#{b['block_id']}]] {b['snippet']}" for b in blocks
    ) or f"[[{doc_id}@v{version}#p01]] {body[:1200]}"
    prompt = (
        "请从以下文档抽取核心专题标签（topics）、带精确引文锚点的关键事实（key_facts）与一句话摘要（summary）。"
        "严禁编造不存在的引文锚点。\n\n"
        f"标题：{doc['title']}\n\n段落：\n{block_lines}"
    )
    extracted = await router.complete_json(prompt, DocumentExtractOutput, model_alias="batch")

    norm_topics = list(dict.fromkeys(_safe_topic_slug(t) for t in (extracted.topics or ["general"])))
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "doc_id": doc_id,
        "version": version,
        "topics": norm_topics,
        "compiled_topics": [],
        "key_facts": extracted.key_facts,
        "summary": extracted.summary,
    }
    with coord.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO extraction_snapshots(doc_id, doc_hash, prompt_ver, model, extracted_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_hash, prompt_ver, model) DO UPDATE SET
                extracted_json = excluded.extracted_json,
                created_at = excluded.created_at
            """,
            (doc_id, doc_hash, prompt_ver, model_name, json.dumps(payload, ensure_ascii=False), now_iso),
        )
    return {
        "doc_id": doc_id,
        "missing": False,
        "reused": False,
        "topics": norm_topics,
        "affected_topics": list(norm_topics),
    }


async def compile_single_topic(
    coord: StorageCoordinator,
    router: Any,
    slug: str,
    *,
    all_snaps: list[tuple[int, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Incrementally compile a single topic Wiki page from extraction_snapshots."""
    norm_slug = _safe_topic_slug(slug)
    snaps = all_snaps
    if snaps is None:
        with coord.db.connect() as conn:
            snap_rows = conn.execute("SELECT id, extracted_json FROM extraction_snapshots ORDER BY id ASC").fetchall()
            snaps = [(int(r["id"]), json.loads(str(r["extracted_json"]))) for r in snap_rows]

    topic_facts: list[str] = []
    matching_snap_ids: list[int] = []
    for snap_id, snap in snaps:
        snap_slugs = [_safe_topic_slug(str(t)) for t in (snap.get("topics") or [])]
        if norm_slug in snap_slugs:
            topic_facts.extend(snap.get("key_facts") or [])
            matching_snap_ids.append(snap_id)

    if not topic_facts:
        return {"slug": norm_slug, "updated": False, "rel_path": None}

    existing_rel = f"wiki/topics/{norm_slug}.md"
    existing_abs = coord.vault_dir / existing_rel
    if not existing_abs.exists():
        with coord.db.connect() as conn:
            wp_row = conn.execute(
                "SELECT rel_path FROM wiki_pages WHERE page_id = ? LIMIT 1",
                (f"topic_{norm_slug}",),
            ).fetchone()
            if wp_row is not None and str(wp_row["rel_path"] or "").strip():
                existing_rel = str(wp_row["rel_path"])
                existing_abs = coord.vault_dir / existing_rel
    existing_body = parse_markdown_file(existing_abs).body if existing_abs.exists() else ""

    compile_prompt = (
        f"请增量更新专题 Wiki 页面 `{norm_slug}`。整合以下经过核实的带引文事实，严禁编造引文。\n\n"
        f"已有页面：\n{existing_body or '(新建专题)'}\n\n"
        "事实清单：\n" + "\n".join(f"- {f}" for f in topic_facts)
    )
    compiled = await router.complete_json(compile_prompt, TopicCompileOutput, model_alias="batch")
    safe_body_md, _ = coord.sanitize_citations(compiled.body_md)
    now_iso = datetime.now(timezone.utc).isoformat()
    if not existing_abs.exists():
        fname = format_vault_filename("topic", compiled.title, timestamp=now_iso, timezone_name=coord.timezone_name)
        existing_rel = f"wiki/topics/{fname}"
        seq = 2
        while (coord.vault_dir / existing_rel).exists():
            existing_rel = f"wiki/topics/{fname[:-3]}_{seq}.md"
            seq += 1
    coord.save_wiki_page(
        existing_rel,
        {
            "id": f"topic_{norm_slug}",
            "title": compiled.title,
            "topic_slug": norm_slug,
            "status": "active",
            "updated_at": now_iso,
        },
        safe_body_md,
        validate_refs=True,
        log_event=("compile", compiled.title),
    )

    # Re-read each matching snapshot inside a synchronous DB transaction so concurrent
    # topic compilations sharing a document snapshot never overwrite each other.
    with coord.db.connect() as conn:
        for snap_id in matching_snap_ids:
            row = conn.execute("SELECT extracted_json FROM extraction_snapshots WHERE id = ?", (snap_id,)).fetchone()
            if row is None:
                continue
            snap = json.loads(str(row["extracted_json"]))
            comp_list = list(snap.get("compiled_topics") or [])
            if norm_slug not in comp_list:
                comp_list.append(norm_slug)
                snap["compiled_topics"] = comp_list
                conn.execute(
                    "UPDATE extraction_snapshots SET extracted_json = ? WHERE id = ?",
                    (json.dumps(snap, ensure_ascii=False), snap_id),
                )

    return {"slug": norm_slug, "updated": True, "rel_path": existing_rel}


async def compile_documents_incrementally(
    coord: StorageCoordinator,
    router: Any,
    doc_ids: list[str],
    *,
    prompt_ver: str = "v1",
    max_concurrency: int = 4,
) -> dict[str, Any]:
    sem = asyncio.Semaphore(max(1, max_concurrency))

    async def _extract_one(did: str) -> dict[str, Any]:
        async with sem:
            return await extract_single_document(coord, router, did, prompt_ver=prompt_ver)

    extract_results = await asyncio.gather(*(_extract_one(did) for did in doc_ids))

    extracted_count = 0
    reused_count = 0
    affected_topics: set[str] = set()
    for res in extract_results:
        if res.get("missing"):
            continue
        if res.get("reused"):
            reused_count += 1
        else:
            extracted_count += 1
        affected_topics.update(res.get("affected_topics") or [])

    updated_pages: list[str] = []
    if affected_topics:
        with coord.db.connect() as conn:
            snap_rows = conn.execute("SELECT id, extracted_json FROM extraction_snapshots ORDER BY id ASC").fetchall()
            all_snaps = [(int(r["id"]), json.loads(str(r["extracted_json"]))) for r in snap_rows]

        async def _compile_one(slug: str) -> dict[str, Any]:
            async with sem:
                return await compile_single_topic(coord, router, slug, all_snaps=all_snaps)

        compile_results = await asyncio.gather(*(_compile_one(slug) for slug in sorted(affected_topics)))
        updated_pages = [
            str(r["rel_path"]) for r in compile_results if r.get("updated") and r.get("rel_path")
        ]
        coord.rebuild_index_md()

    return {
        "extracted": extracted_count,
        "reused": reused_count,
        "updated_topics": updated_pages,
    }
