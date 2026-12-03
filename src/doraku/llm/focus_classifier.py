from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from doraku.daemon.jobs import JobEventBus
from doraku.llm.router import bind_llm_usage_context
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.profile_cards import load_profile_cards

ProgressCallback = Callable[[int, int, str], None]


class DocFocusMatch(BaseModel):
    doc_id: str
    focus_ids: list[str] = Field(default_factory=list)
    reason: str = ""


class FocusBatchClassifyOutput(BaseModel):
    matches: list[DocFocusMatch] = Field(default_factory=list)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def classify_documents_for_focus_items(
    coord: StorageCoordinator,
    router: Any,
    *,
    focus_ids: list[str] | None = None,
    doc_ids: list[str] | None = None,
    batch_size: int = 20,
    max_concurrency: int = 4,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Classify active external documents under focus items (M:N tags).

    - When `focus_ids` is set, only those focus items are re-evaluated; all other
      focus items' existing tags remain completely untouched.
    - When `doc_ids` is set, only those documents are evaluated against target focus items.
    """
    with coord.db.connect() as conn:
        cnt_row = conn.execute("SELECT COUNT(*) FROM focus_items").fetchone()
        if int(cnt_row[0]) == 0 and (coord.vault_dir / "wiki" / "me" / "focus.md").exists():
            pass_sync = True
        else:
            pass_sync = False

    if pass_sync:
        load_profile_cards(coord, "focus")

    with coord.db.connect() as conn:
        if focus_ids is not None:
            clean_fids = [str(fid).strip() for fid in focus_ids if str(fid).strip()]
            if not clean_fids:
                return {"focus_ids": [], "docs_processed": 0, "tagged_relations": 0}
            ph = ",".join("?" for _ in clean_fids)
            focus_rows = conn.execute(
                f"SELECT id, title, bucket, detail, content_hash FROM focus_items WHERE id IN ({ph}) ORDER BY sort_order ASC, created_at ASC",
                tuple(clean_fids),
            ).fetchall()
        else:
            focus_rows = conn.execute(
                "SELECT id, title, bucket, detail, content_hash FROM focus_items ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()

        target_focus = [dict(r) for r in focus_rows]
        if not target_focus:
            return {"focus_ids": [], "docs_processed": 0, "tagged_relations": 0}

        target_focus_ids = [str(f["id"]) for f in target_focus]
        target_focus_hashes = {str(f["id"]): str(f["content_hash"] or "") for f in target_focus}

        if doc_ids is not None:
            clean_dids = [str(did).strip() for did in doc_ids if str(did).strip()]
            if not clean_dids:
                return {"focus_ids": target_focus_ids, "docs_processed": 0, "tagged_relations": 0}
            dph = ",".join("?" for _ in clean_dids)
            doc_rows = conn.execute(
                f"""
                SELECT d.id, d.title, d.source_type, d.current_version,
                       COALESCE(
                           NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                           d.source_type
                       ) AS channel,
                       COALESCE(
                           (SELECT b.snippet FROM doc_blocks b WHERE b.doc_id = d.id AND b.version = d.current_version ORDER BY b.start_line LIMIT 1),
                           ''
                       ) AS lead_snippet
                FROM documents d
                WHERE d.status = 'active' AND d.is_self = 0 AND d.id IN ({dph})
                ORDER BY d.created_at DESC, d.id DESC
                """,
                tuple(clean_dids),
            ).fetchall()
        else:
            doc_rows = conn.execute(
                """
                SELECT d.id, d.title, d.source_type, d.current_version,
                       COALESCE(
                           NULLIF((SELECT disc.channel FROM discoveries disc WHERE disc.doc_id = d.id ORDER BY disc.id ASC LIMIT 1), ''),
                           d.source_type
                       ) AS channel,
                       COALESCE(
                           (SELECT b.snippet FROM doc_blocks b WHERE b.doc_id = d.id AND b.version = d.current_version ORDER BY b.start_line LIMIT 1),
                           ''
                       ) AS lead_snippet
                FROM documents d
                WHERE d.status = 'active' AND d.is_self = 0
                ORDER BY d.created_at DESC, d.id DESC
                """
            ).fetchall()

        docs = [dict(r) for r in doc_rows]
        fph = ",".join("?" for _ in target_focus_ids)
        if doc_ids is None:
            conn.execute(f"DELETE FROM document_focus_tags WHERE focus_id IN ({fph})", tuple(target_focus_ids))
        else:
            actual_dids = [str(d["id"]) for d in docs]
            if actual_dids:
                dph = ",".join("?" for _ in actual_dids)
                conn.execute(
                    f"DELETE FROM document_focus_tags WHERE doc_id IN ({dph}) AND focus_id IN ({fph})",
                    (*actual_dids, *target_focus_ids),
                )

        if not docs:
            if doc_ids is None:
                for fid, chash in target_focus_hashes.items():
                    conn.execute(
                        "UPDATE focus_items SET last_classified_hash = ? WHERE id = ? AND content_hash = ?",
                        (chash, fid, chash),
                    )
            return {"focus_ids": target_focus_ids, "docs_processed": 0, "tagged_relations": 0}

    focus_list_text = "\n".join(
        f"- {f['id']} | {f['title']}" + (f"（{f['detail']}）" if str(f.get("detail") or "").strip() else "")
        for f in target_focus
    )
    safe_batch = max(1, int(batch_size))
    batches = [docs[i : i + safe_batch] for i in range(0, len(docs), safe_batch)]
    total_docs = len(docs)
    done_docs = 0
    tagged_relations = 0
    sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    if on_progress is not None:
        on_progress(0, total_docs, f"正在按关注问题归类 (0/{total_docs})")

    async def _classify_batch(batch: list[dict[str, Any]]) -> None:
        nonlocal done_docs, tagged_relations
        valid_doc_ids = {str(d["id"]) for d in batch}
        docs_text = "\n".join(
            f"- {d['id']} | 来源:{d['channel']} | 标题:{d['title']} | 摘要:{str(d['lead_snippet'] or '')[:180]}"
            for d in batch
        )
        prompt = (
            "请将下列内容条目按用户的「目前关注的问题」进行多标签归类：\n"
            "1. 一篇内容可以同时属于多个关注问题，也可以都不属于（返回空 focus_ids）。\n"
            "2. 仅当内容与某个关注问题有明确相关性时才标注对应 focus_id；严禁编造不在列表中的 focus_id。\n"
            "3. 对每个存在匹配的条目返回 doc_id、focus_ids 列表和简短中文归类理由 reason。\n\n"
            f"关注问题列表：\n{focus_list_text}\n\n"
            f"待归类内容（{len(batch)} 条）：\n{docs_text}"
        )
        async with sem:
            out = await router.complete_json(prompt, FocusBatchClassifyOutput, model_alias="batch")

        now_iso = _utc_now_iso()
        batch_tagged = 0
        with coord.db.connect() as conn:
            live_focus = {
                str(r["id"]): str(r["title"])
                for r in conn.execute("SELECT id, title FROM focus_items").fetchall()
                if str(r["id"]) in target_focus_hashes
            }
            for match in out.matches:
                did = str(match.doc_id or "").strip()
                if did not in valid_doc_ids:
                    continue
                reason = str(match.reason or "")[:160]
                for raw_fid in match.focus_ids or []:
                    fid = str(raw_fid or "").strip()
                    ftitle = live_focus.get(fid)
                    if ftitle is None:
                        continue
                    conn.execute(
                        """
                        INSERT INTO document_focus_tags(doc_id, focus_id, focus_title, confidence, reason, classified_at)
                        VALUES (?, ?, ?, 1.0, ?, ?)
                        ON CONFLICT(doc_id, focus_id) DO UPDATE SET
                            focus_title = excluded.focus_title,
                            reason = excluded.reason,
                            classified_at = excluded.classified_at
                        """,
                        (did, fid, ftitle, reason, now_iso),
                    )
                    batch_tagged += 1

        tagged_relations += batch_tagged
        done_docs += len(batch)
        if on_progress is not None:
            on_progress(done_docs, total_docs, f"正在按关注问题归类 ({done_docs}/{total_docs})")

    await asyncio.gather(*(_classify_batch(b) for b in batches))

    if doc_ids is None:
        with coord.db.connect() as conn:
            for fid, chash in target_focus_hashes.items():
                conn.execute(
                    "UPDATE focus_items SET last_classified_hash = ? WHERE id = ? AND content_hash = ?",
                    (chash, fid, chash),
                )

    return {
        "focus_ids": target_focus_ids,
        "docs_processed": total_docs,
        "tagged_relations": tagged_relations,
    }


class FocusReclassifier:
    """Single-flight background queue that incrementally reclassifies focus items when added/edited."""

    def __init__(
        self,
        coord: StorageCoordinator,
        router: Any,
        event_bus: JobEventBus,
        logger: StructuredLogger,
    ) -> None:
        self.coord = coord
        self.router = router
        self.event_bus = event_bus
        self.logger = logger
        self._pending_focus_ids: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._status: dict[str, Any] = {
            "running": False,
            "done": 0,
            "total": 0,
            "phase": "",
            "target_focus_ids": [],
            "last_error": "",
            "updated_at": None,
        }

    def status(self) -> dict[str, Any]:
        return dict(self._status)

    def enqueue(self, focus_ids: list[str]) -> bool:
        clean = [str(fid).strip() for fid in focus_ids if str(fid).strip()]
        if not clean:
            return False
        self._pending_focus_ids.update(clean)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._worker())
        else:
            self._status["target_focus_ids"] = sorted(
                set(self._status.get("target_focus_ids") or []) | set(clean)
            )
        return True

    def enqueue_unclassified_if_needed(self) -> bool:
        with self.coord.db.connect() as conn:
            ext_count = int(
                conn.execute("SELECT COUNT(*) FROM documents WHERE status = 'active' AND is_self = 0").fetchone()[0]
            )
            if ext_count == 0:
                return False
            rows = conn.execute(
                "SELECT id FROM focus_items WHERE last_classified_hash != content_hash"
            ).fetchall()
        fids = [str(r["id"]) for r in rows]
        if not fids:
            return False
        return self.enqueue(fids)

    async def wait_idle(self) -> None:
        task = self._task
        if task is not None and not task.done():
            await task

    async def _worker(self) -> None:
        try:
            while self._pending_focus_ids:
                batch_fids = sorted(self._pending_focus_ids)
                self._pending_focus_ids.clear()
                self._status = {
                    "running": True,
                    "done": 0,
                    "total": 0,
                    "phase": f"正在重新生成 {len(batch_fids)} 个关注问题的归类关系",
                    "target_focus_ids": batch_fids,
                    "last_error": "",
                    "updated_at": _utc_now_iso(),
                }
                self.event_bus.publish({"type": "focus_reclassify_progress", **self._status})

                def _on_progress(done: int, total: int, phase: str) -> None:
                    self._status = {
                        "running": True,
                        "done": done,
                        "total": total,
                        "phase": phase,
                        "target_focus_ids": batch_fids,
                        "last_error": "",
                        "updated_at": _utc_now_iso(),
                    }
                    self.event_bus.publish({"type": "focus_reclassify_progress", **self._status})

                with bind_llm_usage_context("reclassify_focus", "classify_focus"):
                    res = await classify_documents_for_focus_items(
                        self.coord,
                        self.router,
                        focus_ids=batch_fids,
                        on_progress=_on_progress,
                    )
                self._status = {
                    "running": bool(self._pending_focus_ids),
                    "done": int(res.get("docs_processed") or 0),
                    "total": int(res.get("docs_processed") or 0),
                    "phase": f"归类完成（关联 {res.get('tagged_relations', 0)} 条）",
                    "target_focus_ids": batch_fids,
                    "last_error": "",
                    "updated_at": _utc_now_iso(),
                }
                self.event_bus.publish({"type": "focus_reclassify_done", **self._status})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.log("WARN", "llm.focus_classifier", f"focus reclassify failed: {exc}")
            self._status = {
                "running": False,
                "done": self._status.get("done", 0),
                "total": self._status.get("total", 0),
                "phase": "归类失败",
                "target_focus_ids": self._status.get("target_focus_ids", []),
                "last_error": str(exc)[:300],
                "updated_at": _utc_now_iso(),
            }
            self.event_bus.publish({"type": "focus_reclassify_done", **self._status})
