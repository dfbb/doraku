from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from doraku.storage.coordinator import StorageCoordinator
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


async def compile_documents_incrementally(
    coord: StorageCoordinator,
    router: Any,
    doc_ids: list[str],
    *,
    prompt_ver: str = "v1",
) -> dict[str, Any]:
    model_name = _resolve_model_name(router)
    now_iso = datetime.now(timezone.utc).isoformat()

    extracted_count = 0
    reused_count = 0
    affected_topics: set[str] = set()

    for doc_id in doc_ids:
        with coord.db.connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if doc is None:
                continue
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
            reused_count += 1
            data = json.loads(str(cached["extracted_json"]))
            compiled_topics = set(data.get("compiled_topics") or [])
            for topic in data.get("topics") or []:
                slug = _safe_topic_slug(str(topic))
                if slug not in compiled_topics or not (coord.vault_dir / "wiki" / "topics" / f"{slug}.md").exists():
                    affected_topics.add(slug)
            continue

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
        extracted_count += 1

        norm_topics = [_safe_topic_slug(t) for t in (extracted.topics or ["general"])]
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
        affected_topics.update(norm_topics)

    updated_pages: list[str] = []
    if affected_topics:
        with coord.db.connect() as conn:
            snap_rows = conn.execute("SELECT id, extracted_json FROM extraction_snapshots ORDER BY id ASC").fetchall()
            all_snaps = [(int(r["id"]), json.loads(str(r["extracted_json"]))) for r in snap_rows]

        for slug in sorted(affected_topics):
            topic_facts: list[str] = []
            matching_snap_ids: list[int] = []
            for snap_id, snap in all_snaps:
                if slug in (snap.get("topics") or []):
                    topic_facts.extend(snap.get("key_facts") or [])
                    matching_snap_ids.append(snap_id)
            if not topic_facts:
                continue

            existing_rel = f"wiki/topics/{slug}.md"
            existing_abs = coord.vault_dir / existing_rel
            existing_body = parse_markdown_file(existing_abs).body if existing_abs.exists() else ""

            compile_prompt = (
                f"请增量更新专题 Wiki 页面 `{slug}`。整合以下经过核实的带引文事实，严禁编造引文。\n\n"
                f"已有页面：\n{existing_body or '(新建专题)'}\n\n"
                "事实清单：\n" + "\n".join(f"- {f}" for f in topic_facts)
            )
            compiled = await router.complete_json(compile_prompt, TopicCompileOutput, model_alias="batch")
            coord.save_wiki_page(
                existing_rel,
                {
                    "id": f"topic_{slug}",
                    "title": compiled.title,
                    "topic_slug": slug,
                    "status": "active",
                    "updated_at": now_iso,
                },
                compiled.body_md,
                validate_refs=True,
                log_event=("compile", compiled.title),
            )
            with coord.db.connect() as conn:
                for snap_id, snap in all_snaps:
                    if snap_id in matching_snap_ids:
                        comp_list = list(snap.get("compiled_topics") or [])
                        if slug not in comp_list:
                            comp_list.append(slug)
                            snap["compiled_topics"] = comp_list
                            conn.execute(
                                "UPDATE extraction_snapshots SET extracted_json = ? WHERE id = ?",
                                (json.dumps(snap, ensure_ascii=False), snap_id),
                            )
            updated_pages.append(existing_rel)

        coord.rebuild_index_md()

    return {
        "extracted": extracted_count,
        "reused": reused_count,
        "updated_topics": updated_pages,
    }
