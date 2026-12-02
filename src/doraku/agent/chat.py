from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from typing import Any

from doraku.agent.pi_rpc import PiSandboxPolicy
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import new_id


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ChatService:
    def __init__(
        self,
        coord: StorageCoordinator,
        db: Database,
        pi_factory: Callable[[PiSandboxPolicy], Any],
        logger: StructuredLogger,
        *,
        default_provider: str = "sudocode-claude",
        default_model: str = "claude-sonnet-5-5",
    ) -> None:
        self.coord = coord
        self.db = db
        self.pi_factory = pi_factory
        self.logger = logger
        self.default_provider = default_provider
        self.default_model = default_model

    def create_session(
        self,
        title: str,
        context_refs: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        sess_id = new_id("sess_")
        now = _utc_now_iso()
        chosen_model = model or self.default_model
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions(id, title, model, context_refs_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    sess_id,
                    title or "新研究对话",
                    chosen_model,
                    json.dumps(context_refs or [], ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return {
            "id": sess_id,
            "title": title or "新研究对话",
            "model": chosen_model,
            "context_refs": context_refs or [],
            "created_at": now,
            "updated_at": now,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM chat_sessions ORDER BY updated_at DESC").fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "model": r["model"],
                "context_refs": json.loads(r["context_refs_json"] or "[]"),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            r = conn.execute("SELECT * FROM chat_sessions WHERE id = ?", (session_id,)).fetchone()
        if r is None:
            raise KeyError(f"Unknown chat session: {session_id}")
        return {
            "id": r["id"],
            "title": r["title"],
            "model": r["model"],
            "context_refs": json.loads(r["context_refs_json"] or "[]"),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY created_at ASC, id ASC",
                (session_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "citations": json.loads(r["citations_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def _build_context_block(self, context_refs: list[dict[str, Any]]) -> str:
        snippets: list[str] = []
        for ref in context_refs:
            ref_type = str(ref.get("type") or "")
            ref_id = str(ref.get("id") or "")
            if ref_type == "viewpoint" and ref_id:
                p = self.coord.vault_dir / "wiki" / "me" / "viewpoints" / f"{ref_id}.md"
                if p.exists():
                    snippets.append(f"[Viewpoint {ref_id}]\n{p.read_text(encoding='utf-8')[:2500]}")
            elif ref_type == "topic" and ref_id:
                p = self.coord.vault_dir / "wiki" / "topics" / f"{ref_id}.md"
                if p.exists():
                    snippets.append(f"[Topic {ref_id}]\n{p.read_text(encoding='utf-8')[:2500]}")
            elif ref_type == "document" and ref_id:
                with self.db.connect() as conn:
                    doc = conn.execute("SELECT rel_path FROM documents WHERE id = ?", (ref_id,)).fetchone()
                if doc:
                    p = self.coord.vault_dir / str(doc["rel_path"])
                    if p.exists():
                        snippets.append(f"[Document {ref_id}]\n{p.read_text(encoding='utf-8')[:2500]}")
        return "\n\n".join(snippets)

    async def send_message(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
        provider: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        session = self.get_session(session_id)
        now = _utc_now_iso()
        user_msg_id = new_id("msg_")
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_messages(id, session_id, role, content, citations_json, created_at)
                VALUES (?, ?, 'user', ?, '[]', ?)
                """,
                (user_msg_id, session_id, text, now),
            )
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE id = ?",
                (now, session_id),
            )

        staging_dir = self.coord.runtime_dir / "staging" / session_id
        staging_dir.mkdir(parents=True, exist_ok=True)
        sandbox = PiSandboxPolicy(self.coord.vault_dir, staging_dir)

        ctx_block = self._build_context_block(session["context_refs"])
        full_prompt = (
            f"Read-only research Q&A. Cite real evidence as [[doc_id@vN#anchor]].\n"
            + (f"\nBound Context:\n{ctx_block}\n" if ctx_block else "")
            + f"\nUser Question:\n{text}"
        )

        chosen_model = model or session["model"] or self.default_model
        chosen_provider = provider or (
            "sudocode-gpt" if chosen_model.startswith("gpt-") else self.default_provider
        )
        client = self.pi_factory(sandbox)
        chunks: list[str] = []
        await client.start(chosen_provider, chosen_model)
        try:
            async for ev in client.prompt(full_prompt):
                if ev.type == "delta":
                    delta = str(ev.payload.get("delta") or "")
                    if delta:
                        chunks.append(delta)
                        yield {"type": "delta", "session_id": session_id, "delta": delta}
        finally:
            await client.close()

        reply_text = "".join(chunks)
        cites = [f"{d}@v{v}#{a}" for d, v, a in self.coord.extract_citations(reply_text)]
        asst_msg_id = new_id("msg_")
        done_now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_messages(id, session_id, role, content, citations_json, created_at)
                VALUES (?, ?, 'assistant', ?, ?, ?)
                """,
                (asst_msg_id, session_id, reply_text, json.dumps(cites, ensure_ascii=False), done_now),
            )
            conn.execute(
                "UPDATE chat_sessions SET model = ?, updated_at = ? WHERE id = ?",
                (chosen_model, done_now, session_id),
            )
        yield {
            "type": "done",
            "session_id": session_id,
            "message_id": asst_msg_id,
            "citations": cites,
        }

    def propose_from_selection(self, text: str, source_work_or_doc_id: str) -> dict[str, Any]:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Selection text cannot be empty")
        prop_id = new_id("prop_")
        now = _utc_now_iso()
        rel_path = f"wiki/proposals/{prop_id}.md"
        title = f"摘选观点提案：{cleaned[:28]}"
        evidence_refs: list[str] = []
        if source_work_or_doc_id.startswith("doc_"):
            evidence_refs.append(f"{source_work_or_doc_id}@v1#p01")

        fm = {
            "id": prop_id,
            "proposal_type": "new_viewpoint",
            "status": "pending",
            "target_id": "",
            "title": title,
            "old_statement": "",
            "proposed_statement": cleaned,
            "evidence_refs": evidence_refs,
            "source_ref": source_work_or_doc_id,
        }
        body = f"# {title}\n\n## 摘选表述\n{cleaned}\n\n来源：`{source_work_or_doc_id}`\n"
        self.coord.save_wiki_page(
            rel_path,
            fm,
            body,
            validate_refs=False,
            log_event=("proposal_from_selection", title),
        )
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO proposals(
                    id, proposal_type, status, target_id, title, old_statement, proposed_statement,
                    evidence_refs_json, rel_path, created_at, updated_at
                ) VALUES (?, 'new_viewpoint', 'pending', '', ?, '', ?, ?, ?, ?, ?)
                """,
                (
                    prop_id,
                    title,
                    cleaned,
                    json.dumps(evidence_refs, ensure_ascii=False),
                    rel_path,
                    now,
                    now,
                ),
            )
        return {
            "id": prop_id,
            "status": "pending",
            "title": title,
            "proposed_statement": cleaned,
            "rel_path": rel_path,
        }
