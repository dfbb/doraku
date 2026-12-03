from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from doraku.ingest.dedup import IngestResult, ingest_document
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import BlockRecord, index_markdown_blocks

_PERSONAL_SUPPORTED_EXTS = frozenset({".md", ".markdown", ".txt", ".pdf", ".epub"})
_PERSONAL_IGNORED_DIRS = frozenset({"node_modules", "__pycache__"})

_DATE_8_RE = re.compile(r"^(20\d{2})(\d{2})(\d{2})[-_\s]+(.+)$")
_DATE_6_RE = re.compile(r"^(20\d{2})(\d{2})[-_\s]+(.+)$")
_DATE_4_RE = re.compile(r"^(20\d{2})[-_\s]+(.+)$")

_STANDALONE_TS_RE = re.compile(r"^\s*(?:(\d{1,2})[:：])?(\d{1,2})[:：](\d{2})\s*$")
_INLINE_TS_RE = re.compile(r"[（(\[](?:(\d{1,2})[:：])?(\d{1,2})[:：](\d{2})[）)\]]")
_LEADING_TS_RE = re.compile(r"^(?:[（(\[]?(?:(\d{1,2})[:：])?(\d{1,2})[:：](\d{2})[）)\]]?\s*)+")
_NON_SPEAKER_PREFIX_RE = re.compile(r"^(?:!\[|<https?://|https?://|ftp://|data:|\[[^\]]+\]\()", re.IGNORECASE)
_SPEAKER_RE = re.compile(r"^([^\s:：#>\[\]()<>!/]{1,20})[:：]\s*(.*)$")
_QUOTED_PREFIX_RE = re.compile(r"^(?:>\s*|(?:引用|转引|摘录)[:：]\s*)")
_SAFE_SKILL_SLUG_RE = re.compile(r"[/\\\x00:*?\"<>|\s]+")


def _normalize_ts(h: str | None, m: str, s: str) -> str:
    hours = int(h) if h is not None else 0
    return f"{hours:02d}:{int(m):02d}:{int(s):02d}"


def extract_filename_metadata(path: Path) -> dict[str, Any]:
    p = Path(path)
    stem = p.stem.strip()
    published_at: str | None = None
    title = stem

    if m := _DATE_8_RE.match(stem):
        published_at = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        title = m.group(4).strip()
    elif m := _DATE_6_RE.match(stem):
        published_at = f"{m.group(1)}-{m.group(2)}"
        title = m.group(3).strip()
    elif m := _DATE_4_RE.match(stem):
        published_at = m.group(1)
        title = m.group(2).strip()

    parent_names = {part.lower() for part in p.parts[:-1]}
    if parent_names & {"caifang", "interview", "interviews"} or "采访" in stem or "访谈" in stem:
        source_type = "personal_interview"
    elif parent_names & {"speech", "speeches", "ppt", "talks"} or "演讲" in stem or "分享" in stem:
        source_type = "personal_speech"
    elif parent_names & {"think", "thinking", "notes", "worldview"}:
        source_type = "personal_note"
    else:
        source_type = "personal_note"

    return {
        "title": title or stem,
        "published_at": published_at,
        "source_type": source_type,
        "occasion": title if source_type in {"personal_interview", "personal_speech"} else "",
    }


def parse_interview_blocks(text: str, owner_names: list[str]) -> list[BlockRecord]:
    normalized_owners = {name.strip().lower() for name in owner_names if name.strip()}
    lines = text.replace("\r\n", "\n").split("\n")
    blocks: list[BlockRecord] = []

    idx = 0
    total = len(lines)
    seq = 0
    pending_ts: str | None = None
    last_role: str = "interviewer"
    last_speaker: str | None = None

    while idx < total:
        if not lines[idx].strip():
            idx += 1
            continue

        # Collect contiguous non-empty paragraph
        start = idx
        while idx < total and lines[idx].strip():
            idx += 1
        end = idx - 1
        para_text = "\n".join(lines[start : end + 1]).strip()

        # Check standalone timestamp line
        if start == end:
            ts_m = _STANDALONE_TS_RE.match(para_text)
            if ts_m:
                pending_ts = _normalize_ts(ts_m.group(1), ts_m.group(2), ts_m.group(3))
                continue

        # Extract inline timestamp if present
        block_ts = pending_ts
        pending_ts = None
        inline_m = _INLINE_TS_RE.search(para_text)
        if inline_m and block_ts is None:
            block_ts = _normalize_ts(inline_m.group(1), inline_m.group(2), inline_m.group(3))

        # Check quoted / excerpted block
        if _QUOTED_PREFIX_RE.match(para_text):
            role = "quoted"
            speaker_name = None
        else:
            speaker_probe = _LEADING_TS_RE.sub("", para_text).lstrip()
            sp_m = None if _NON_SPEAKER_PREFIX_RE.match(speaker_probe) else _SPEAKER_RE.match(speaker_probe)
            if sp_m and sp_m.group(1).lower() not in {"http", "https", "ftp", "data", "mailto"}:
                candidate = sp_m.group(1).strip()
                speaker_name = candidate
                role = "self" if candidate.lower() in normalized_owners else "interviewer"
                last_role = role
                last_speaker = speaker_name
            else:
                role = last_role
                speaker_name = last_speaker

        seq += 1
        blocks.append(
            BlockRecord(
                block_id=f"p{seq:02d}",
                start_line=start + 1,
                end_line=end + 1,
                snippet=para_text[:240],
                speaker_role=role,
                speaker_name=speaker_name,
                timestamp=block_ts,
                locator_type="timestamp" if block_ts else "paragraph",
            )
        )

    return blocks


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def scan_personal_directory(
    root_dir: Path,
    *,
    max_file_bytes: int = 50 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """Recursively scan a read-only personal documents directory without modifying source files."""
    root = Path(root_dir)
    if not root.exists():
        raise FileNotFoundError(f"Personal documents directory does not exist: {root_dir}")
    if not root.is_dir():
        raise NotADirectoryError(f"Personal documents path is not a directory: {root_dir}")
    if not os.access(root, os.R_OK | os.X_OK):
        raise PermissionError(f"Personal documents directory is not readable: {root_dir}")

    root_resolved = root.resolve(strict=True)
    discovered: list[dict[str, Any]] = []
    seen_resolved: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in _PERSONAL_IGNORED_DIRS
        )
        dir_obj = Path(dirpath)
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            ext = Path(fname).suffix.lower()
            if ext not in _PERSONAL_SUPPORTED_EXTS:
                continue
            candidate = dir_obj / fname
            try:
                resolved_file = candidate.resolve(strict=True)
            except OSError:
                continue
            if not resolved_file.is_relative_to(root_resolved):
                continue
            if not resolved_file.is_file() or resolved_file in seen_resolved:
                continue
            try:
                size_bytes = int(resolved_file.stat().st_size)
            except OSError:
                continue
            if size_bytes > max_file_bytes:
                continue

            seen_resolved.add(resolved_file)
            rel_path = candidate.relative_to(root).as_posix()
            if ext in {".pdf", ".epub"}:
                source_type = "book"
            else:
                source_type = str(extract_filename_metadata(Path(rel_path))["source_type"])

            discovered.append(
                {
                    "abs_path": str(resolved_file),
                    "rel_path": rel_path,
                    "source_type": source_type,
                    "size_bytes": size_bytes,
                }
            )

    discovered.sort(key=lambda item: item["rel_path"])
    return discovered


def import_personal_file(
    coord: StorageCoordinator,
    file_path: Path,
    *,
    owner_names: list[str],
    source_type: str | None = None,
    import_as_skill: bool = False,
) -> IngestResult:
    p = Path(file_path)
    meta = extract_filename_metadata(p)
    resolved_type = source_type or ("skill_source" if import_as_skill else meta["source_type"])
    text = _read_text_with_fallback(p)

    if resolved_type == "personal_interview":
        blocks = parse_interview_blocks(text, owner_names=owner_names)
        if blocks and all(b.speaker_name is None for b in blocks):
            default_owner = owner_names[0] if owner_names else ""
            for blk in blocks:
                if blk.speaker_role != "quoted":
                    blk.speaker_role = "self"
                    blk.speaker_name = default_owner or None
    else:
        blocks = index_markdown_blocks(text)
        default_owner = owner_names[0] if owner_names else ""
        for blk in blocks:
            blk.speaker_role = "self"
            blk.speaker_name = default_owner or None

    res = ingest_document(
        coord,
        title=meta["title"],
        body=text,
        source_type=resolved_type,
        channel="personal_import",
        origin_ref=str(p),
        author=owner_names[0] if owner_names else "",
        is_self=True,
        published_at=meta["published_at"],
        occasion=meta["occasion"],
        blocks=blocks,
    )

    if import_as_skill:
        slug = _SAFE_SKILL_SLUG_RE.sub("-", meta["title"]).strip("-") or res.doc_id
        skill_rel = f"skills/{slug}/SKILL.md"
        skill_fm = {
            "name": slug,
            "description": f"Imported personal style/methodology skill from {meta['title']}",
            "source_doc_id": res.doc_id,
            "source_version": res.version,
            "source_ref": f"{res.doc_id}@v{res.version}#p01",
            "title": meta["title"],
        }
        skill_body = f"<!-- source: [[{res.doc_id}@v{res.version}#p01]] -->\n\n{text}"
        coord.save_wiki_page(
            skill_rel,
            skill_fm,
            skill_body,
            validate_refs=False,
            log_event=("skill_import", meta["title"]),
        )

    return res
