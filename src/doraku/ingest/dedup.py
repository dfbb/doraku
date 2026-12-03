from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import (
    BlockRecord,
    atomic_write_text,
    dump_markdown,
    new_id,
    parse_markdown_file,
)

_TRACKING_PARAMS = frozenset(
    {
        "spm",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "ref",
        "ref_src",
        "si",
        "feature",
    }
)

_SOURCE_TO_CATEGORY = {
    "personal_interview": "personal/interviews",
    "personal_speech": "personal/speeches",
    "personal_note": "personal/notes",
    "rss": "rss",
    "web": "web",
    "book": "books",
    "bookmark": "web",
    "zhihu": "web",
    "weibo": "web",
    "x": "web",
    "youtube": "web",
    "hackernews": "web",
    "skill_source": "personal/notes",
    "upload": "uploads",
}


@dataclass(slots=True)
class IngestResult:
    doc_id: str
    version: int
    deduplicated: bool
    rel_path: str


def canonicalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower() or "https"
    host = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host

    path = parts.path or ""
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    filtered_qs.sort(key=lambda pair: (pair[0], pair[1]))
    query = urlencode(filtered_qs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def compute_content_hash(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_discovery(
    coord: StorageCoordinator,
    doc_id: str,
    rel_path: str,
    channel: str,
    origin_ref: str,
    collector_note: str,
) -> None:
    with coord._thread_lock:
        now = _utc_now_iso()
        with coord.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO discoveries(doc_id, channel, discovered_at, origin_ref, collector_note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (doc_id, channel, now, origin_ref, collector_note),
            )
        abs_path = coord.vault_dir / rel_path
        if abs_path.exists():
            parsed = parse_markdown_file(abs_path)
            fm = dict(parsed.frontmatter)
            disc_list = list(fm.get("discoveries") or [])
            disc_list.append(
                {
                    "channel": channel,
                    "discovered_at": now,
                    "origin_ref": origin_ref,
                    "collector_note": collector_note,
                }
            )
            fm["discoveries"] = disc_list
            rendered = dump_markdown(fm, parsed.body)
            sha = atomic_write_text(abs_path, rendered)
            coord._record_sync_stamp(rel_path, abs_path, sha, rendered)


def ingest_document(
    coord: StorageCoordinator,
    *,
    title: str,
    body: str,
    source_type: str,
    channel: str,
    origin_ref: str,
    author: str = "",
    is_self: bool = False,
    published_at: str | None = None,
    occasion: str = "",
    canonical_url: str = "",
    blocks: list[BlockRecord] | None = None,
    attachments: list[str] | None = None,
    collector_note: str = "",
    doc_id_override: str | None = None,
) -> IngestResult:
    norm_url = canonicalize_url(canonical_url)
    c_hash = compute_content_hash(body)
    now = _utc_now_iso()

    with coord.db.connect() as conn:
        existing = None
        if norm_url:
            existing = conn.execute(
                "SELECT id, current_version, content_hash, rel_path FROM documents WHERE canonical_url = ? LIMIT 1",
                (norm_url,),
            ).fetchone()
        if existing is None:
            existing = conn.execute(
                "SELECT id, current_version, content_hash, rel_path FROM documents WHERE content_hash = ? LIMIT 1",
                (c_hash,),
            ).fetchone()

    if existing is not None:
        existing_id = str(existing["id"])
        existing_ver = int(existing["current_version"])
        existing_rel = str(existing["rel_path"])
        if str(existing["content_hash"]) == c_hash:
            _append_discovery(coord, existing_id, existing_rel, channel, origin_ref, collector_note)
            return IngestResult(
                doc_id=existing_id,
                version=existing_ver,
                deduplicated=True,
                rel_path=existing_rel,
            )

        # Same canonical_url with changed content -> preserve v1, save new version
        new_ver = existing_ver + 1
        category = _SOURCE_TO_CATEGORY.get(source_type, "uploads")
        fm = {
            "id": existing_id,
            "version": new_ver,
            "content_hash": f"sha256:{c_hash}",
            "title": title,
            "source_type": source_type,
            "author": author,
            "is_self": is_self,
            "published_at": published_at,
            "occasion": occasion,
            "canonical_url": norm_url,
            "discoveries": [
                {
                    "channel": channel,
                    "discovered_at": now,
                    "origin_ref": origin_ref,
                    "collector_note": collector_note,
                }
            ],
            "attachments": list(attachments or []),
        }
        abs_path = coord.save_raw_document(
            existing_id,
            new_ver,
            category,
            title,
            fm,
            body,
            blocks=blocks,
        )
        rel_path = abs_path.relative_to(coord.vault_dir).as_posix()
        with coord.db.connect() as conn:
            conn.execute(
                "UPDATE documents SET content_hash = ? WHERE id = ?",
                (c_hash, existing_id),
            )
            conn.execute(
                """
                INSERT INTO discoveries(doc_id, channel, discovered_at, origin_ref, collector_note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (existing_id, channel, now, origin_ref, collector_note),
            )
        return IngestResult(doc_id=existing_id, version=new_ver, deduplicated=False, rel_path=rel_path)

    doc_id = doc_id_override or new_id("doc_")
    category = _SOURCE_TO_CATEGORY.get(source_type, "uploads")
    fm = {
        "id": doc_id,
        "version": 1,
        "content_hash": f"sha256:{c_hash}",
        "title": title,
        "source_type": source_type,
        "author": author,
        "is_self": is_self,
        "published_at": published_at,
        "occasion": occasion,
        "canonical_url": norm_url,
        "discoveries": [
            {
                "channel": channel,
                "discovered_at": now,
                "origin_ref": origin_ref,
                "collector_note": collector_note,
            }
        ],
        "rating": {
            "auto_score": None,
            "auto_reason": "",
            "manual_score": None,
            "display_score": None,
            "rated_at": None,
        },
        "stance": "unmarked",
        "attachments": list(attachments or []),
    }
    abs_path = coord.save_raw_document(
        doc_id,
        1,
        category,
        title,
        fm,
        body,
        blocks=blocks,
    )
    rel_path = abs_path.relative_to(coord.vault_dir).as_posix()
    with coord.db.connect() as conn:
        conn.execute(
            "UPDATE documents SET content_hash = ? WHERE id = ?",
            (c_hash, doc_id),
        )
        conn.execute(
            """
            INSERT INTO discoveries(doc_id, channel, discovered_at, origin_ref, collector_note)
            VALUES (?, ?, ?, ?, ?)
            """,
            (doc_id, channel, now, origin_ref, collector_note),
        )
    return IngestResult(doc_id=doc_id, version=1, deduplicated=False, rel_path=rel_path)
