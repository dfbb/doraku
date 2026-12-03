from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from typing import Any

from doraku.agent.pi_rpc import PiSandboxPolicy
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator, format_vault_filename
from doraku.storage.db import Database
from doraku.storage.markdown import new_id

_SAFE_REF_ID_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$")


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
        model_providers: dict[str, str] | None = None,
    ) -> None:
        self.coord = coord
        self.db = db
        self.pi_factory = pi_factory
        self.logger = logger
        self.default_provider = default_provider
        self.default_model = default_model
        self.model_providers = dict(model_providers or {})

    def _resolve_provider(self, chosen_model: str, explicit_provider: str | None = None) -> str:
        if explicit_provider:
            return explicit_provider
        if chosen_model in self.model_providers:
            return self.model_providers[chosen_model]
        if chosen_model.startswith("gpt-"):
            return "sudocode-gpt"
        if chosen_model.startswith("claude-"):
            return "sudocode-claude"
        return self.default_provider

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
        vp_root = (self.coord.vault_dir / "wiki" / "me" / "viewpoints").resolve()
        topic_root = (self.coord.vault_dir / "wiki" / "topics").resolve()
        for ref in context_refs:
            ref_type = str(ref.get("type") or "")
            ref_id = str(ref.get("id") or "").strip()
            if not ref_id:
                continue
            if ref_type == "viewpoint":
                if not _SAFE_REF_ID_RE.match(ref_id):
                    continue
                rel_candidate = f"wiki/me/viewpoints/{ref_id}.md"
                with self.db.connect() as conn:
                    vp_row = conn.execute("SELECT rel_path FROM viewpoints WHERE id = ?", (ref_id,)).fetchone()
                    if vp_row is not None and str(vp_row["rel_path"] or "").strip():
                        rel_candidate = str(vp_row["rel_path"])
                try:
                    _, p = self.coord._resolve_in_vault(rel_candidate)
                except ValueError:
                    continue
                if vp_root in p.parents and p.exists():
                    snippets.append(f"[Viewpoint {ref_id}]\n{p.read_text(encoding='utf-8')[:2500]}")
            elif ref_type == "topic":
                if not _SAFE_REF_ID_RE.match(ref_id):
                    continue
                try:
                    _, p = self.coord._resolve_in_vault(f"wiki/topics/{ref_id}.md")
                except ValueError:
                    continue
                if topic_root in p.parents and p.exists():
                    snippets.append(f"[Topic {ref_id}]\n{p.read_text(encoding='utf-8')[:2500]}")
            elif ref_type == "document":
                with self.db.connect() as conn:
                    doc = conn.execute("SELECT rel_path FROM documents WHERE id = ?", (ref_id,)).fetchone()
                if doc:
                    try:
                        _, p = self.coord._resolve_in_vault(str(doc["rel_path"]))
                    except ValueError:
                        continue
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
        prior_messages = self.get_messages(session_id)[-12:]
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
        history_block = ""
        if prior_messages:
            hist_lines = [
                f"{'User' if m['role'] == 'user' else 'Assistant'}: {str(m['content'])[:1200]}"
                for m in prior_messages
            ]
            history_block = "\nConversation History:\n" + "\n".join(hist_lines) + "\n"

        full_prompt = (
            "Read-only research Q&A. Cite real evidence as [[doc_id@vN#anchor]].\n"
            + (f"\nBound Context:\n{ctx_block}\n" if ctx_block else "")
            + history_block
            + f"\nUser Question:\n{text}"
        )

        chosen_model = model or session["model"] or self.default_model
        chosen_provider = self._resolve_provider(chosen_model, provider)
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
        title = f"摘选观点提案：{cleaned[:28]}"
        fname = format_vault_filename("proposal", title, timestamp=now, timezone_name=self.coord.timezone_name)
        rel_path = f"wiki/proposals/{fname}"
        seq = 2
        while (self.coord.vault_dir / rel_path).exists():
            rel_path = f"wiki/proposals/{fname[:-3]}_{seq}.md"
            seq += 1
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
