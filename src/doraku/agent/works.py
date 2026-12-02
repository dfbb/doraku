from __future__ import annotations

import os
import re
import shutil
import zipfile
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from doraku.agent.pi_rpc import PiSandboxPolicy
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import (
    atomic_write_text,
    dump_markdown,
    new_id,
    parse_markdown_file,
    parse_markdown_text,
)

_SAFE_SLUG_RE = re.compile(r"[/\\\x00:*?\"<>|\s]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_str() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _safe_slug(text: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", text.strip()).strip(".-")
    return (cleaned or "work")[:60]


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _validate_pptx_file(path: Path) -> None:
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError(f"Expected non-empty deck.pptx at {path}")
    if not zipfile.is_zipfile(path):
        raise RuntimeError(f"Generated deck.pptx is not a valid OOXML archive: {path}")


class WorkService:
    def __init__(
        self,
        coord: StorageCoordinator,
        pi_factory: Callable[[PiSandboxPolicy], Any],
        logger: StructuredLogger,
        *,
        default_provider: str = "sudocode-claude",
        default_model: str = "claude-sonnet-5-5",
        model_providers: dict[str, str] | None = None,
    ) -> None:
        self.coord = coord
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

    def _load_skill_text(self, skill_name: str) -> str:
        p = self.coord.vault_dir / "skills" / skill_name / "SKILL.md"
        if p.exists():
            return p.read_text(encoding="utf-8")
        return ""

    def _load_viewpoints_context(self, viewpoint_refs: list[tuple[str, int]]) -> str:
        chunks: list[str] = []
        for vp_id, ver in viewpoint_refs:
            vp_path = self.coord.vault_dir / "wiki" / "me" / "viewpoints" / f"{vp_id}.md"
            if vp_path.exists():
                chunks.append(f"### Viewpoint {vp_id} (target v{ver})\n{vp_path.read_text(encoding='utf-8')}")
        return "\n\n".join(chunks)

    def _sync_work_citations(
        self,
        work_id: str,
        frontmatter: dict[str, Any],
        body: str,
        explicit_vp_refs: list[tuple[str, int]] | None = None,
    ) -> None:
        vp_pairs: set[tuple[str, int]] = set(explicit_vp_refs or [])
        for entry in frontmatter.get("used_viewpoints") or []:
            if isinstance(entry, dict) and entry.get("id"):
                vp_pairs.add((str(entry["id"]), int(entry.get("version") or 1)))

        doc_refs = self.coord.extract_citations(body)
        with self.coord.db.connect() as conn:
            conn.execute("DELETE FROM work_citations WHERE work_id = ?", (work_id,))
            for vp_id, ver in sorted(vp_pairs):
                conn.execute(
                    """
                    INSERT INTO work_citations(work_id, ref_type, target_id, target_version, anchor)
                    VALUES (?, 'viewpoint', ?, ?, '')
                    """,
                    (work_id, vp_id, ver),
                )
            for doc_id, ver, anchor in doc_refs:
                conn.execute(
                    """
                    INSERT INTO work_citations(work_id, ref_type, target_id, target_version, anchor)
                    VALUES (?, 'document', ?, ?, ?)
                    """,
                    (work_id, doc_id, ver, anchor),
                )

    def _validate_all_source_citations(self, source_md: str) -> tuple[dict[str, Any], str]:
        parsed = parse_markdown_text(source_md)
        self.coord.validate_citations(parsed.body)
        fm_cites = parsed.frontmatter.get("citations") or []
        if fm_cites:
            synthetic = " ".join(f"[[{str(c).strip('[]')}]]" for c in fm_cites if str(c).strip())
            self.coord.validate_citations(synthetic)
        return parsed.frontmatter, parsed.body

    async def generate_work(
        self,
        work_type: Literal["ppt", "blog", "social"],
        skill_name: str,
        *,
        topic: str,
        audience: str,
        duration_min: int | None,
        viewpoint_refs: list[tuple[str, int]],
        instructions: str = "",
        session_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        self.coord.ensure_vault_layout()
        work_id = new_id("work_")
        sess_id = session_id or new_id("sess_")
        staging_dir = self.coord.runtime_dir / "staging" / sess_id
        staging_dir.mkdir(parents=True, exist_ok=True)
        sandbox = PiSandboxPolicy(self.coord.vault_dir, staging_dir)

        skill_text = self._load_skill_text(skill_name)
        vp_ctx = self._load_viewpoints_context(viewpoint_refs)
        prompt = (
            f"Use skill `{skill_name}` to create a `{work_type}` work in your current staging working directory.\n"
            f"Topic: {topic}\nAudience: {audience}\n"
            f"Duration (min): {duration_min if duration_min is not None else 'N/A'}\n"
            f"Required viewpoints: {viewpoint_refs}\n"
            f"Extra instructions: {instructions or '(none)'}\n\n"
            f"Write `source.md` (with YAML frontmatter and exact `[[doc_id@vN#anchor]]` citations)"
            + (
                ", `speaker_notes.md`, `build_notes.md`, and a customized `deck.pptx` via Python scripts."
                if work_type == "ppt"
                else "."
            )
            + (f"\n\n--- SKILL ({skill_name}) ---\n{skill_text}" if skill_text else "")
            + (f"\n\n--- VIEWPOINTS ---\n{vp_ctx}" if vp_ctx else "")
        )

        chosen_model = model or self.default_model
        chosen_provider = self._resolve_provider(chosen_model, provider)
        client = self.pi_factory(sandbox)
        await client.start(chosen_provider, chosen_model)
        try:
            async for ev in client.prompt(prompt):
                if ev.type == "delta":
                    yield {"type": "delta", "session_id": sess_id, "delta": ev.payload.get("delta", "")}
        finally:
            await client.close()

        staged_source = staging_dir / "source.md"
        if not staged_source.exists():
            raise RuntimeError(f"Pi Agent did not produce source.md in {staging_dir}")
        source_text = staged_source.read_text(encoding="utf-8")
        fm, body = self._validate_all_source_citations(source_text)

        staged_pptx = staging_dir / "deck.pptx"
        if work_type == "ppt":
            _validate_pptx_file(staged_pptx)

        title = str(fm.get("title") or topic)
        dir_rel = f"works/{_today_str()}-{_safe_slug(title)}-{work_id[-6:]}"
        work_dir = self.coord.vault_dir / dir_rel
        source_rel = f"{dir_rel}/source.md"
        notes_rel = ""
        pptx_rel = ""

        now = _utc_now_iso()
        fm_out = dict(fm)
        fm_out["id"] = work_id
        fm_out["work_type"] = work_type
        fm_out["status"] = "draft"
        fm_out.setdefault("title", title)
        fm_out.setdefault("audience", audience)
        if duration_min is not None:
            fm_out["duration_min"] = duration_min
        if viewpoint_refs and not fm_out.get("used_viewpoints"):
            fm_out["used_viewpoints"] = [{"id": vid, "version": v} for vid, v in viewpoint_refs]

        with self.coord._thread_lock:
            work_dir.mkdir(parents=True, exist_ok=True)
            rendered_source = dump_markdown(fm_out, body)
            sha = atomic_write_text(work_dir / "source.md", rendered_source)
            self.coord._record_sync_stamp(source_rel, work_dir / "source.md", sha, rendered_source)

            staged_notes = staging_dir / "speaker_notes.md"
            if staged_notes.exists():
                notes_rel = f"{dir_rel}/speaker_notes.md"
                _atomic_copy_file(staged_notes, work_dir / "speaker_notes.md")

            staged_build = staging_dir / "build_notes.md"
            if staged_build.exists():
                _atomic_copy_file(staged_build, work_dir / "build_notes.md")

            if staged_pptx.exists():
                pptx_rel = f"{dir_rel}/deck.pptx"
                _atomic_copy_file(staged_pptx, work_dir / "deck.pptx")

            with self.coord.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO works(
                        id, work_type, title, status, skill_name, audience, duration_min,
                        dir_rel_path, source_rel_path, notes_rel_path, pptx_rel_path,
                        session_id, created_at, updated_at
                    ) VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        work_id,
                        work_type,
                        title,
                        skill_name,
                        audience,
                        duration_min,
                        dir_rel,
                        source_rel,
                        notes_rel,
                        pptx_rel,
                        sess_id,
                        now,
                        now,
                    ),
                )
            self._sync_work_citations(work_id, fm_out, body, explicit_vp_refs=viewpoint_refs)
            self.coord.db.upsert_search_fts(work_id, "works", title, body)
            self.coord.rebuild_index_md()
            self.coord.append_wiki_log("work_created", f"{title} ({work_id})")

        yield {
            "type": "done",
            "work_id": work_id,
            "session_id": sess_id,
            "dir_rel_path": dir_rel,
            "source_rel_path": source_rel,
            "pptx_path": str(self.coord.vault_dir / pptx_rel) if pptx_rel else "",
        }

    def get_work(self, work_id: str) -> dict[str, Any]:
        with self.coord.db.connect() as conn:
            row = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown work: {work_id}")
            cites = [
                dict(c)
                for c in conn.execute(
                    "SELECT ref_type, target_id, target_version, anchor FROM work_citations WHERE work_id = ?",
                    (work_id,),
                ).fetchall()
            ]
        data = dict(row)
        src_abs = self.coord.vault_dir / str(row["source_rel_path"])
        data["source_md"] = src_abs.read_text(encoding="utf-8") if src_abs.exists() else ""
        notes_rel = str(row["notes_rel_path"] or "")
        notes_abs = (self.coord.vault_dir / notes_rel) if notes_rel else None
        data["speaker_notes_md"] = (
            notes_abs.read_text(encoding="utf-8") if notes_abs and notes_abs.exists() else ""
        )
        pptx_rel = str(row["pptx_rel_path"] or "")
        data["pptx_path"] = str(self.coord.vault_dir / pptx_rel) if pptx_rel else ""
        data["citations"] = cites
        return data

    def list_works(self) -> list[dict[str, Any]]:
        with self.coord.db.connect() as conn:
            rows = conn.execute("SELECT * FROM works ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    def update_work_source(self, work_id: str, new_source_md: str) -> dict[str, Any]:
        with self.coord._thread_lock:
            work = self.get_work(work_id)
            if work["status"] == "finalized":
                raise ValueError(f"Work {work_id} is finalized and cannot be overwritten")
            fm, body = self._validate_all_source_citations(new_source_md)
            src_rel = str(work["source_rel_path"])
            src_abs = self.coord.vault_dir / src_rel
            sha = atomic_write_text(src_abs, new_source_md)
            self.coord._record_sync_stamp(src_rel, src_abs, sha, new_source_md)
            now = _utc_now_iso()
            title = str(fm.get("title") or work["title"])
            with self.coord.db.connect() as conn:
                conn.execute(
                    "UPDATE works SET title = ?, updated_at = ? WHERE id = ?",
                    (title, now, work_id),
                )
            self._sync_work_citations(work_id, fm, body)
            self.coord.db.upsert_search_fts(work_id, "works", title, body)
            return self.get_work(work_id)

    async def reexport_pptx(
        self,
        work_id: str,
        instructions: str = "",
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        work = self.get_work(work_id)
        if work["status"] == "finalized":
            yield {
                "type": "error",
                "work_id": work_id,
                "error": f"Work {work_id} is finalized and cannot be re-exported",
            }
            return
        skill_name = work["skill_name"] or "speech-ppt"
        staging_dir = self.coord.runtime_dir / "staging" / f"reexport-{new_id('')}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        sandbox = PiSandboxPolicy(self.coord.vault_dir, staging_dir)

        # Stage current edited source.md + build_notes.md for Pi to read
        (staging_dir / "source.md").write_text(work["source_md"], encoding="utf-8")
        build_notes_abs = self.coord.vault_dir / str(work["dir_rel_path"]) / "build_notes.md"
        build_notes = build_notes_abs.read_text(encoding="utf-8") if build_notes_abs.exists() else ""
        if build_notes:
            (staging_dir / "build_notes.md").write_text(build_notes, encoding="utf-8")

        skill_text = self._load_skill_text(skill_name)
        prompt = (
            f"Re-export `deck.pptx` and `speaker_notes.md` in your staging directory from the updated `source.md`.\n"
            f"Do NOT alter the user's edited prose in `source.md`.\n"
            f"User re-export instructions: {instructions or '(preserve visual style and sync slide edits)'}\n"
            + (f"\n--- PREVIOUS VISUAL NOTES ---\n{build_notes}" if build_notes else "")
            + (f"\n\n--- SKILL ({skill_name}) ---\n{skill_text}" if skill_text else "")
        )

        chosen_model = model or self.default_model
        chosen_provider = self._resolve_provider(chosen_model, provider)
        client = self.pi_factory(sandbox)
        try:
            await client.start(chosen_provider, chosen_model)
            async for ev in client.prompt(prompt):
                if ev.type == "delta":
                    yield {"type": "delta", "work_id": work_id, "delta": ev.payload.get("delta", "")}
            staged_pptx = staging_dir / "deck.pptx"
            _validate_pptx_file(staged_pptx)
        except Exception as exc:
            self.logger.log(
                "ERROR",
                "agent.works",
                f"reexport_pptx failed for {work_id}",
                error_kind=type(exc).__name__,
                detail={"work_id": work_id, "error": str(exc)[:300]},
            )
            yield {"type": "error", "work_id": work_id, "error": str(exc)}
            return
        finally:
            await client.close()

        work_dir = self.coord.vault_dir / str(work["dir_rel_path"])
        pptx_rel = f"{work['dir_rel_path']}/deck.pptx"
        notes_rel = work["notes_rel_path"] or f"{work['dir_rel_path']}/speaker_notes.md"
        now = _utc_now_iso()

        with self.coord._thread_lock:
            _atomic_copy_file(staging_dir / "deck.pptx", work_dir / "deck.pptx")
            if (staging_dir / "speaker_notes.md").exists():
                _atomic_copy_file(staging_dir / "speaker_notes.md", work_dir / "speaker_notes.md")
            if (staging_dir / "build_notes.md").exists():
                _atomic_copy_file(staging_dir / "build_notes.md", work_dir / "build_notes.md")
            with self.coord.db.connect() as conn:
                conn.execute(
                    "UPDATE works SET pptx_rel_path = ?, notes_rel_path = ?, updated_at = ? WHERE id = ?",
                    (pptx_rel, notes_rel, now, work_id),
                )
            self.coord.append_wiki_log("work_reexported", f"{work['title']} ({work_id})")

        yield {
            "type": "done",
            "work_id": work_id,
            "pptx_path": str(work_dir / "deck.pptx"),
            "notes_rel_path": notes_rel,
        }

    def finalize_work(self, work_id: str) -> dict[str, Any]:
        with self.coord._thread_lock:
            work = self.get_work(work_id)
            src_rel = str(work["source_rel_path"])
            src_abs = self.coord.vault_dir / src_rel
            parsed = parse_markdown_file(src_abs)
            fm = dict(parsed.frontmatter)
            now = _utc_now_iso()
            fm["status"] = "finalized"
            fm["finalized_at"] = now
            rendered = dump_markdown(fm, parsed.body)
            sha = atomic_write_text(src_abs, rendered)
            self.coord._record_sync_stamp(src_rel, src_abs, sha, rendered)
            with self.coord.db.connect() as conn:
                conn.execute(
                    "UPDATE works SET status = 'finalized', updated_at = ? WHERE id = ?",
                    (now, work_id),
                )
            self.coord.append_wiki_log("work_finalized", f"{work['title']} ({work_id})")
            return self.get_work(work_id)

    def get_affected_works(self, viewpoint_id: str) -> list[dict[str, Any]]:
        with self.coord.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT w.id AS work_id, w.title, w.status, w.source_rel_path,
                       wc.target_version AS used_version,
                       v.current_version AS current_version
                FROM work_citations wc
                JOIN works w ON w.id = wc.work_id
                JOIN viewpoints v ON v.id = wc.target_id
                WHERE wc.ref_type = 'viewpoint'
                  AND wc.target_id = ?
                  AND wc.target_version < v.current_version
                ORDER BY w.updated_at DESC
                """,
                (viewpoint_id,),
            ).fetchall()
        return [dict(r) for r in rows]
