from __future__ import annotations

import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import threading
import unicodedata
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, IO
from zoneinfo import ZoneInfo

from doraku.storage.db import Database
from doraku.storage.git_versioning import VaultGitRepo
from doraku.storage.markdown import (
    BlockRecord,
    atomic_write_text,
    dump_markdown,
    index_markdown_blocks,
    parse_markdown_file,
    parse_markdown_text,
)

CITATION_RE = re.compile(r"\[\[(?P<doc_id>[A-Za-z0-9_\-]+)@v(?P<version>\d+)#(?P<anchor>[^\]]+)\]\]")
_UNSAFE_SLUG_RE = re.compile(r"[/\\\x00:*?\"<>|]+")
VAULT_FILENAME_RE = re.compile(r"^[a-z0-9]+_\d{14}_[^/\\]+\.md$")

_SOURCE_FILENAME_ALIASES: dict[str, str] = {
    "personal_interview": "interview",
    "personal_speech": "speech",
    "personal_note": "note",
    "skill_source": "skill",
    "bookmark": "web",
}


class CitationValidationError(ValueError):
    """Raised when a Markdown document references a non-existent document version or anchor."""


class VaultLockError(RuntimeError):
    """Raised when another daemon process already holds the Vault process lock."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_slug(raw_slug: str) -> str:
    cleaned = _UNSAFE_SLUG_RE.sub("-", raw_slug.strip()).strip(".- ")
    return (cleaned or "untitled")[:80]


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2EBEF
    )


def sanitize_filename_title(title: str, max_cjk: int = 10) -> str:
    """Strip all punctuation/symbols/whitespace and truncate at max_cjk Chinese-equivalent chars."""
    max_units = max(2, int(max_cjk) * 2)
    out: list[str] = []
    units = 0
    for ch in (title or "").strip():
        cat = unicodedata.category(ch)
        if not cat or cat[0] not in ("L", "N"):
            continue
        weight = 2 if _is_cjk_char(ch) else 1
        if units + weight > max_units:
            break
        out.append(ch)
        units += weight
    return "".join(out) or "untitled"


def normalize_filename_source(source: str) -> str:
    raw = (source or "").strip().lower()
    mapped = _SOURCE_FILENAME_ALIASES.get(raw, raw)
    cleaned = re.sub(r"[^a-z0-9]+", "", mapped)
    return cleaned or "doc"


def _parse_ts_for_filename(timestamp: str | datetime | None, timezone_name: str = "Asia/Shanghai") -> str:
    dt: datetime | None = None
    if isinstance(timestamp, datetime):
        dt = timestamp
    elif isinstance(timestamp, str) and timestamp.strip():
        raw = timestamp.strip()
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(iso)
        except ValueError:
            dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(timezone_name)
        dt_local = dt.astimezone(tz)
    except Exception:
        dt_local = dt.astimezone()
    return dt_local.strftime("%Y%m%d%H%M%S")


def format_vault_filename(
    source: str,
    title: str,
    *,
    timestamp: str | datetime | None = None,
    version: int = 1,
    timezone_name: str = "Asia/Shanghai",
) -> str:
    src = normalize_filename_source(source)
    ts = _parse_ts_for_filename(timestamp, timezone_name=timezone_name)
    clean_title = sanitize_filename_title(title, max_cjk=10)
    if version > 1:
        return f"{src}_{ts}_{clean_title}_v{version}.md"
    return f"{src}_{ts}_{clean_title}.md"


def _extract_year(frontmatter: dict[str, Any]) -> str:
    pub = str(frontmatter.get("published_at") or "").strip()
    if len(pub) >= 4 and pub[:4].isdigit():
        return pub[:4]
    return datetime.now(timezone.utc).strftime("%Y")


class StorageCoordinator:
    def __init__(
        self,
        vault_dir: Path,
        runtime_dir: Path,
        db: Database,
        *,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.vault_dir = Path(vault_dir)
        self.runtime_dir = Path(runtime_dir)
        self.db = db
        self.timezone_name = timezone_name or "Asia/Shanghai"
        self.git = VaultGitRepo(self.vault_dir, timezone_name=self.timezone_name)
        self._thread_lock = threading.RLock()
        self._async_lock: asyncio.Lock | None = None
        self._lock_fh: IO[str] | None = None
        self._git_batch_depth = 0
        self._git_batch_dirty = False

    @contextmanager
    def batch_commit(
        self,
        message: str,
        *,
        tag_before: str | None = None,
        tag_after: str | None = None,
        allow_empty: bool = False,
    ) -> Iterator[None]:
        with self._thread_lock:
            is_outermost = self._git_batch_depth == 0
            if is_outermost:
                self.git.ensure_repo()
                if tag_before:
                    self.git.tag_current(tag_before, f"snapshot before {message}")
            self._git_batch_depth += 1
            try:
                yield
            except BaseException:
                self._git_batch_depth -= 1
                if is_outermost:
                    self._git_batch_dirty = False
                raise
            else:
                self._git_batch_depth -= 1
                if is_outermost:
                    dirty = self._git_batch_dirty
                    self._git_batch_dirty = False
                    if dirty or allow_empty or tag_after:
                        self.git.commit_all(message, allow_empty=allow_empty, tag=tag_after)

    def _maybe_git_commit(self, message: str) -> None:
        if self._git_batch_depth > 0:
            self._git_batch_dirty = True
            return
        self.git.commit_all(message)

    @property
    def async_write_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def _resolve_in_vault(self, rel_path: str) -> tuple[str, Path]:
        norm_rel = Path(rel_path).as_posix().lstrip("/")
        vault_root = self.vault_dir.resolve()
        target = (vault_root / norm_rel).resolve()
        if target != vault_root and vault_root not in target.parents:
            raise ValueError(f"Path escapes vault boundary: {rel_path}")
        return norm_rel, target

    def acquire_process_lock(self) -> None:
        state_dir = self.runtime_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = state_dir / "daemon.lock"
        fh = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fh.close()
            raise VaultLockError(f"Another doraku instance holds {lock_path}") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        self._lock_fh = fh

    def release_process_lock(self) -> None:
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_fh.close()
                self._lock_fh = None

    def ensure_vault_layout(self) -> None:
        dirs = [
            "raw/personal/speeches",
            "raw/personal/interviews",
            "raw/personal/notes",
            "raw/rss",
            "raw/web",
            "raw/books",
            "raw/uploads",
            "raw/assets",
            "wiki/me/viewpoints",
            "wiki/me/predictions",
            "wiki/me/.history",
            "wiki/topics",
            "wiki/proposals",
            "skills",
            "works",
        ]
        for rel in dirs:
            (self.vault_dir / rel).mkdir(parents=True, exist_ok=True)
        (self.runtime_dir / "state").mkdir(parents=True, exist_ok=True)
        (self.runtime_dir / "logs").mkdir(parents=True, exist_ok=True)
        (self.runtime_dir / "staging").mkdir(parents=True, exist_ok=True)

    def _backup_me_history(self, rel_path: str, old_text: str) -> Path | None:
        if not rel_path.startswith("wiki/me/") or rel_path.startswith("wiki/me/.history/"):
            return None
        if not old_text:
            return None
        hist_dir = self.vault_dir / "wiki" / "me" / ".history"
        hist_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(rel_path).stem
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        candidate = hist_dir / f"{stem}-{ts}.md"
        seq = 1
        while candidate.exists():
            candidate = hist_dir / f"{stem}-{ts}-{seq}.md"
            seq += 1
        atomic_write_text(candidate, old_text)
        return candidate

    def _record_sync_stamp(self, rel_path: str, abs_path: Path, sha256: str, text: str) -> None:
        stat_res = abs_path.stat()
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO file_sync_stamps(rel_path, mtime_ns, sha256, last_snapshot_text, last_synced_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(rel_path) DO UPDATE SET
                    mtime_ns = excluded.mtime_ns,
                    sha256 = excluded.sha256,
                    last_snapshot_text = excluded.last_snapshot_text,
                    last_synced_at = excluded.last_synced_at
                """,
                (rel_path, stat_res.st_mtime_ns, sha256, text, now),
            )

    def extract_citations(self, text: str) -> list[tuple[str, int, str]]:
        refs: list[tuple[str, int, str]] = []
        for match in CITATION_RE.finditer(text):
            refs.append((match.group("doc_id"), int(match.group("version")), match.group("anchor")))
        return refs

    def validate_citations(self, text: str) -> list[str]:
        refs = self.extract_citations(text)
        if not refs:
            return []
        missing: list[str] = []
        valid: list[str] = []
        with self.db.connect() as conn:
            for doc_id, version, anchor in refs:
                ref_label = f"{doc_id}@v{version}#{anchor}"
                ver_row = conn.execute(
                    "SELECT 1 FROM document_versions WHERE doc_id = ? AND version = ?",
                    (doc_id, version),
                ).fetchone()
                if not ver_row:
                    missing.append(ref_label)
                    continue
                blk_row = conn.execute(
                    """
                    SELECT 1 FROM doc_blocks
                    WHERE doc_id = ? AND version = ?
                      AND (block_id = ? OR (? LIKE 't=%' AND timestamp = substr(?, 3)))
                    """,
                    (doc_id, version, anchor, anchor, anchor),
                ).fetchone()
                if not blk_row:
                    missing.append(ref_label)
                    continue
                valid.append(ref_label)
        if missing:
            raise CitationValidationError(f"Unresolved citations: {', '.join(missing)}")
        return valid

    def sanitize_citations(self, text: str) -> tuple[str, list[str]]:
        """Repair or drop unresolved [[doc_id@vN#anchor]] citations produced by LLMs."""
        if not text or "[[" not in text:
            return text, []

        actions: list[str] = []
        block_cache: dict[tuple[str, int], list[tuple[str, str, str | None]]] = {}
        latest_ver_cache: dict[str, int | None] = {}

        def _parse_block_num(bid: str) -> int | None:
            m = re.match(r"^[A-Za-z]+(\d+)$", bid.strip())
            return int(m.group(1)) if m else None

        with self.db.connect() as conn:
            def _get_blocks(doc_id: str, version: int) -> list[tuple[str, str, str | None]]:
                key = (doc_id, version)
                if key not in block_cache:
                    ver_exists = conn.execute(
                        "SELECT 1 FROM document_versions WHERE doc_id = ? AND version = ?",
                        (doc_id, version),
                    ).fetchone()
                    if not ver_exists:
                        block_cache[key] = []
                    else:
                        rows = conn.execute(
                            """
                            SELECT block_id, COALESCE(timestamp, '') AS ts, speaker_role
                            FROM doc_blocks
                            WHERE doc_id = ? AND version = ?
                            ORDER BY start_line ASC, rowid ASC
                            """,
                            (doc_id, version),
                        ).fetchall()
                        block_cache[key] = [(str(r["block_id"]), str(r["ts"]), r["speaker_role"]) for r in rows]
                return block_cache[key]

            def _get_latest_version(doc_id: str) -> int | None:
                if doc_id not in latest_ver_cache:
                    row = conn.execute(
                        "SELECT MAX(version) AS v FROM document_versions WHERE doc_id = ?",
                        (doc_id,),
                    ).fetchone()
                    latest_ver_cache[doc_id] = int(row["v"]) if row and row["v"] is not None else None
                return latest_ver_cache[doc_id]

            def _pick_nearest_block(
                blocks: list[tuple[str, str, str | None]],
                anchor: str,
            ) -> str:
                target_num = _parse_block_num(anchor)
                self_blocks = [b for b in blocks if b[2] == "self"]
                pool = self_blocks or blocks
                if target_num is not None:
                    numbered: list[tuple[int, int, str]] = []
                    for idx, b in enumerate(pool):
                        bnum = _parse_block_num(b[0])
                        if bnum is not None:
                            numbered.append((abs(bnum - target_num), idx, b[0]))
                    if numbered:
                        numbered.sort(key=lambda x: (x[0], x[1]))
                        return numbered[0][2]
                return pool[0][0]

            def _replace(match: re.Match[str]) -> str:
                doc_id = match.group("doc_id")
                version = int(match.group("version"))
                anchor = match.group("anchor")
                ref_label = f"{doc_id}@v{version}#{anchor}"

                blocks = _get_blocks(doc_id, version)
                for bid, ts, _ in blocks:
                    if bid == anchor or (anchor.startswith("t=") and ts and ts == anchor[2:]):
                        return match.group(0)

                if blocks:
                    fixed_anchor = _pick_nearest_block(blocks, anchor)
                    actions.append(f"repaired:{ref_label}->{doc_id}@v{version}#{fixed_anchor}")
                    return f"[[{doc_id}@v{version}#{fixed_anchor}]]"

                latest_v = _get_latest_version(doc_id)
                if latest_v is not None and latest_v != version:
                    latest_blocks = _get_blocks(doc_id, latest_v)
                    if latest_blocks:
                        fixed_anchor = _pick_nearest_block(latest_blocks, anchor)
                        actions.append(f"repaired:{ref_label}->{doc_id}@v{latest_v}#{fixed_anchor}")
                        return f"[[{doc_id}@v{latest_v}#{fixed_anchor}]]"

                actions.append(f"dropped:{ref_label}")
                return ""

            cleaned = CITATION_RE.sub(_replace, text)

        if actions:
            cleaned = re.sub(r"[（(]\s*[,，;；、\s]*[）)]", "", cleaned)
            cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        return cleaned, actions

    def save_raw_document(
        self,
        doc_id: str,
        version: int,
        category: str,
        slug: str,
        frontmatter: dict[str, Any],
        body: str,
        blocks: list[BlockRecord] | None = None,
    ) -> Path:
        with self._thread_lock:
            self.ensure_vault_layout()
            year = _extract_year(frontmatter)
            safe_cat = "/".join(_safe_slug(part) for part in Path(category).parts if part not in {"", ".", ".."})
            title_for_name = str(frontmatter.get("title") or slug)

            discoveries_raw = frontmatter.get("discoveries")
            first_disc = discoveries_raw[0] if isinstance(discoveries_raw, list) and discoveries_raw and isinstance(discoveries_raw[0], dict) else {}
            first_channel = str(first_disc.get("channel") or "").strip()
            if first_channel and first_channel not in {"bookmark", "personal_import"}:
                source_prefix = first_channel
            else:
                source_prefix = str(frontmatter.get("source_type") or "doc")
            ingest_ts = first_disc.get("discovered_at") or frontmatter.get("created_at")

            existing_rel: str | None = None
            with self.db.connect() as conn:
                ver_row = conn.execute(
                    "SELECT rel_path FROM document_versions WHERE doc_id = ? AND version = ?",
                    (doc_id, version),
                ).fetchone()
                if ver_row is not None:
                    cand = str(ver_row["rel_path"] or "")
                    if cand and VAULT_FILENAME_RE.match(Path(cand).name):
                        existing_rel = cand

            if existing_rel:
                norm_rel, abs_path = self._resolve_in_vault(existing_rel)
            else:
                base_filename = format_vault_filename(
                    source_prefix,
                    title_for_name,
                    timestamp=ingest_ts,
                    version=version,
                    timezone_name=self.timezone_name,
                )
                rel_path = f"raw/{safe_cat}/{year}/{base_filename}"
                norm_rel, abs_path = self._resolve_in_vault(rel_path)
                seq = 2
                stem = Path(base_filename).stem
                while abs_path.exists():
                    owner_id = ""
                    try:
                        owner_id = str(parse_markdown_file(abs_path).frontmatter.get("id") or "")
                    except Exception:
                        owner_id = ""
                    if owner_id == doc_id:
                        break
                    alt_rel = f"raw/{safe_cat}/{year}/{stem}_{seq}.md"
                    norm_rel, abs_path = self._resolve_in_vault(alt_rel)
                    seq += 1

            fm = dict(frontmatter)
            fm["id"] = doc_id
            fm["version"] = version
            content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
            fm.setdefault("content_hash", f"sha256:{content_hash}")

            rendered = dump_markdown(fm, body)
            file_sha = atomic_write_text(abs_path, rendered)
            block_list = blocks if blocks is not None else index_markdown_blocks(body)
            now = _utc_now_iso()

            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO documents(
                        id, current_version, title, source_type, author, is_self,
                        published_at, occasion, canonical_url, content_hash,
                        evidence_cluster_id, validity_period, rel_path, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        current_version = MAX(documents.current_version, excluded.current_version),
                        title = excluded.title,
                        source_type = excluded.source_type,
                        author = excluded.author,
                        is_self = excluded.is_self,
                        published_at = excluded.published_at,
                        occasion = excluded.occasion,
                        canonical_url = CASE
                            WHEN excluded.canonical_url != '' THEN excluded.canonical_url
                            ELSE documents.canonical_url
                        END,
                        content_hash = excluded.content_hash,
                        validity_period = excluded.validity_period,
                        rel_path = excluded.rel_path,
                        updated_at = excluded.updated_at
                    """,
                    (
                        doc_id,
                        version,
                        str(fm.get("title") or slug),
                        str(fm.get("source_type") or "upload"),
                        str(fm.get("author") or ""),
                        1 if fm.get("is_self") else 0,
                        fm.get("published_at"),
                        str(fm.get("occasion") or ""),
                        str(fm.get("canonical_url") or ""),
                        content_hash,
                        fm.get("evidence_cluster_id"),
                        str(fm.get("validity_period") or ""),
                        norm_rel,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO document_versions(doc_id, version, content_hash, rel_path, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(doc_id, version) DO UPDATE SET
                        content_hash = excluded.content_hash,
                        rel_path = excluded.rel_path
                    """,
                    (doc_id, version, content_hash, norm_rel, now),
                )
                conn.execute(
                    "DELETE FROM doc_blocks WHERE doc_id = ? AND version = ?",
                    (doc_id, version),
                )
                conn.executemany(
                    """
                    INSERT INTO doc_blocks(
                        doc_id, version, block_id, locator_type,
                        speaker_role, speaker_name, timestamp,
                        start_line, end_line, snippet
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            doc_id,
                            version,
                            blk.block_id,
                            blk.locator_type,
                            blk.speaker_role,
                            blk.speaker_name,
                            blk.timestamp,
                            blk.start_line,
                            blk.end_line,
                            blk.snippet,
                        )
                        for blk in block_list
                    ],
                )

            self.db.upsert_search_fts(doc_id, "raw", str(fm.get("title") or slug), body)
            self._record_sync_stamp(norm_rel, abs_path, file_sha, rendered)
            self._maybe_git_commit(f"ingest({normalize_filename_source(source_prefix)}): {title_for_name[:60]}")
            return abs_path

    @staticmethod
    def _classify_wiki_path(norm_rel: str) -> tuple[str, str]:
        if norm_rel.startswith("wiki/me/"):
            return "me", "wiki/me"
        if norm_rel.startswith("wiki/proposals/"):
            return "proposal", "wiki/proposals"
        if norm_rel.startswith("wiki/topics/"):
            return "topic", "wiki/topics"
        if norm_rel.startswith("skills/"):
            return "skill", "skills"
        return "wiki", "wiki"

    def save_wiki_page(
        self,
        rel_path: str,
        frontmatter: dict[str, Any],
        body: str,
        *,
        validate_refs: bool = True,
        log_event: tuple[str, str] | None = None,
    ) -> Path:
        with self._thread_lock:
            self.ensure_vault_layout()
            norm_rel, abs_path = self._resolve_in_vault(rel_path)

            if validate_refs:
                self.validate_citations(body)

            rendered = dump_markdown(frontmatter, body)
            if abs_path.exists():
                existing = abs_path.read_text(encoding="utf-8")
                if existing != rendered:
                    self._backup_me_history(norm_rel, existing)

            file_sha = atomic_write_text(abs_path, rendered)
            now = _utc_now_iso()
            page_id = str(frontmatter.get("id") or Path(norm_rel).stem)
            title = str(frontmatter.get("title") or Path(norm_rel).stem)
            status = str(frontmatter.get("status") or "active")

            page_type, fts_scope = self._classify_wiki_path(norm_rel)

            refs = self.extract_citations(body)
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO wiki_pages(rel_path, page_id, page_type, title, status, content_hash, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        page_id = excluded.page_id,
                        page_type = excluded.page_type,
                        title = excluded.title,
                        status = excluded.status,
                        content_hash = excluded.content_hash,
                        updated_at = excluded.updated_at
                    """,
                    (norm_rel, page_id, page_type, title, status, file_sha, now),
                )
                conn.execute("DELETE FROM page_links WHERE from_rel_path = ?", (norm_rel,))
                if refs:
                    conn.executemany(
                        """
                        INSERT INTO page_links(from_rel_path, target_ref, target_doc_id, target_version, target_block_id, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (norm_rel, f"{d}@v{v}#{a}", d, v, a, now)
                            for d, v, a in refs
                        ],
                    )

            self.db.upsert_search_fts(page_id, fts_scope, title, body)
            self._record_sync_stamp(norm_rel, abs_path, file_sha, rendered)

            if log_event is not None:
                self.append_wiki_log(log_event[0], log_event[1])

            self._maybe_git_commit(f"wiki({page_type}): {title[:60]}")
            return abs_path

    def reconcile_external_edits(self) -> list[str]:
        with self._thread_lock:
            changed: list[str] = []
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT rel_path, mtime_ns, sha256, last_snapshot_text FROM file_sync_stamps"
                ).fetchall()

            now = _utc_now_iso()
            for row in rows:
                rel_path = str(row["rel_path"])
                _, abs_path = self._resolve_in_vault(rel_path)
                if not abs_path.exists():
                    continue
                stat_res = abs_path.stat()
                disk_text = abs_path.read_text(encoding="utf-8")
                disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
                if disk_sha == row["sha256"]:
                    if stat_res.st_mtime_ns != row["mtime_ns"]:
                        self._record_sync_stamp(rel_path, abs_path, disk_sha, disk_text)
                    continue

                changed.append(rel_path)
                if rel_path.startswith("wiki/me/") and not rel_path.startswith("wiki/me/.history/"):
                    self._backup_me_history(rel_path, str(row["last_snapshot_text"] or ""))

                parsed = parse_markdown_text(disk_text)
                fm = parsed.frontmatter
                body = parsed.body

                if rel_path.startswith("raw/"):
                    doc_id = str(fm.get("id") or "")
                    version = int(fm.get("version") or 1)
                    if doc_id:
                        blocks = index_markdown_blocks(body)
                        body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
                        with self.db.connect() as conn:
                            conn.execute(
                                """
                                UPDATE documents
                                SET title = ?, content_hash = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (str(fm.get("title") or Path(rel_path).stem), body_hash, now, doc_id),
                            )
                            conn.execute(
                                "DELETE FROM doc_blocks WHERE doc_id = ? AND version = ?",
                                (doc_id, version),
                            )
                            conn.executemany(
                                """
                                INSERT INTO doc_blocks(
                                    doc_id, version, block_id, locator_type,
                                    speaker_role, speaker_name, timestamp,
                                    start_line, end_line, snippet
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                [
                                    (
                                        doc_id,
                                        version,
                                        blk.block_id,
                                        blk.locator_type,
                                        blk.speaker_role,
                                        blk.speaker_name,
                                        blk.timestamp,
                                        blk.start_line,
                                        blk.end_line,
                                        blk.snippet,
                                    )
                                    for blk in blocks
                                ],
                            )
                        self.db.upsert_search_fts(
                            doc_id,
                            "raw",
                            str(fm.get("title") or Path(rel_path).stem),
                            body,
                        )
                else:
                    page_id = str(fm.get("id") or Path(rel_path).stem)
                    title = str(fm.get("title") or Path(rel_path).stem)
                    status = str(fm.get("status") or "active")
                    page_type, fts_scope = self._classify_wiki_path(rel_path)
                    with self.db.connect() as conn:
                        conn.execute(
                            """
                            UPDATE wiki_pages
                            SET page_id = ?, page_type = ?, title = ?, status = ?, content_hash = ?, updated_at = ?
                            WHERE rel_path = ?
                            """,
                            (page_id, page_type, title, status, disk_sha, now, rel_path),
                        )
                        conn.execute("DELETE FROM search_fts WHERE doc_id = ? AND scope != 'raw'", (page_id,))
                        if rel_path.startswith("wiki/me/viewpoints/"):
                            cur_ver = int(fm.get("current_version") or 1)
                            conn.execute(
                                "UPDATE viewpoints SET title = ?, current_version = ?, status = ?, updated_at = ? WHERE id = ? OR rel_path = ?",
                                (title, cur_ver, status, now, page_id, rel_path),
                            )
                            for v in fm.get("versions") or []:
                                if isinstance(v, dict) and v.get("version"):
                                    conn.execute(
                                        """
                                        INSERT INTO viewpoint_versions(
                                            viewpoint_id, version, statement, conditions, effective_from,
                                            revision_reason, trigger_proposal_id, evidence_refs_json, created_at
                                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                        ON CONFLICT(viewpoint_id, version) DO UPDATE SET
                                            statement = excluded.statement,
                                            conditions = excluded.conditions,
                                            revision_reason = excluded.revision_reason
                                        """,
                                        (
                                            page_id,
                                            int(v["version"]),
                                            str(v.get("statement") or ""),
                                            str(v.get("conditions") or ""),
                                            str(v.get("effective_from") or ""),
                                            str(v.get("revision_reason") or ""),
                                            v.get("trigger_proposal_id"),
                                            json.dumps(v.get("evidence_refs") or [], ensure_ascii=False),
                                            now,
                                        ),
                                    )
                        elif rel_path.startswith("wiki/me/predictions/"):
                            conn.execute(
                                "UPDATE predictions SET title = ?, deadline = COALESCE(?, deadline), review_status = ?, updated_at = ? WHERE id = ? OR rel_path = ?",
                                (title, fm.get("deadline"), str(fm.get("review_status") or status), now, page_id, rel_path),
                            )
                        elif rel_path.startswith("wiki/proposals/"):
                            conn.execute(
                                "UPDATE proposals SET title = ?, status = ?, updated_at = ? WHERE id = ? OR rel_path = ?",
                                (title, status, now, page_id, rel_path),
                            )
                    self.db.upsert_search_fts(page_id, fts_scope, title, body)

                self._record_sync_stamp(rel_path, abs_path, disk_sha, disk_text)

            if changed:
                self._maybe_git_commit(f"wiki(external): reconcile {len(changed)} externally edited file(s)")
            return changed

    def rebuild_index_md(self) -> Path:
        with self._thread_lock:
            self.ensure_vault_layout()
            with self.db.connect() as conn:
                pages = conn.execute(
                    "SELECT rel_path, page_type, title, status, updated_at FROM wiki_pages ORDER BY page_type, rel_path"
                ).fetchall()
                doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
                work_count = conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
                focus_rows = conn.execute(
                    """
                    SELECT f.id, f.title, f.bucket, COUNT(t.doc_id) AS doc_count
                    FROM focus_items f
                    LEFT JOIN document_focus_tags t ON t.focus_id = f.id
                    GROUP BY f.id, f.title, f.bucket
                    ORDER BY f.sort_order ASC, f.created_at ASC
                    """
                ).fetchall()
                output_count = conn.execute(
                    "SELECT COUNT(*) FROM documents WHERE is_self = 1 AND source_type IN ('personal_interview', 'personal_speech')"
                ).fetchone()[0]

            lines = [
                "# Doraku Wiki Index",
                "",
                f"- Documents: {doc_count}",
                f"- Focus Categories: {len(focus_rows)}",
                f"- Personal Outputs (Interviews & Speeches): {output_count}",
                f"- Works: {work_count}",
                "",
                "## Current Focus (`wiki/me/focus.md`)",
            ]
            if focus_rows:
                for fr in focus_rows:
                    lines.append(f"- [{fr['title']}](wiki/me/focus.md) ({fr['bucket']}: {fr['doc_count']} docs)")
            else:
                lines.append("- _(empty)_")

            lines.extend(["", "## Personal Knowledge (`wiki/me/`)"])
            me_pages = [p for p in pages if p["page_type"] == "me"]
            if me_pages:
                for p in me_pages:
                    lines.append(f"- [{p['title']}]({p['rel_path']}) (`{p['status']}`)")
            else:
                lines.append("- _(empty)_")

            lines.extend(["", "## Topics (`wiki/topics/`)"])
            topic_pages = [p for p in pages if p["page_type"] == "topic"]
            if topic_pages:
                for p in topic_pages:
                    lines.append(f"- [{p['title']}]({p['rel_path']})")
            else:
                lines.append("- _(empty)_")

            lines.extend(["", "## Proposals (`wiki/proposals/`)"])
            prop_pages = [p for p in pages if p["page_type"] == "proposal"]
            if prop_pages:
                for p in prop_pages:
                    lines.append(f"- [{p['title']}]({p['rel_path']}) (`{p['status']}`)")
            else:
                lines.append("- _(empty)_")

            index_path = self.vault_dir / "wiki" / "index.md"
            atomic_write_text(index_path, "\n".join(lines) + "\n")
            self._maybe_git_commit("wiki(index): rebuild index")
            return index_path

    def append_wiki_log(self, event: str, title: str, detail: str = "") -> None:
        with self._thread_lock:
            self.ensure_vault_layout()
            log_path = self.vault_dir / "wiki" / "log.md"
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            entry = f"## [{ts}] {event} | {title}\n"
            if detail:
                entry += f"{detail}\n"
            entry += "\n"
            existing = log_path.read_text(encoding="utf-8") if log_path.exists() else "# Doraku Wiki Log\n\n"
            atomic_write_text(log_path, existing + entry)
