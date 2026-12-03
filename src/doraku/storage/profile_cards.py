from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from doraku.storage.coordinator import CITATION_RE, StorageCoordinator
from doraku.storage.markdown import new_id, parse_markdown_file

FOCUS_BUCKETS: tuple[str, ...] = ("long_term", "current_focus", "occasional", "paused")

FOCUS_BUCKET_LABELS: dict[str, str] = {
    "long_term": "长期核心关注",
    "current_focus": "近期高优关注",
    "occasional": "偶发跟踪",
    "paused": "已暂停/冷处理",
}

PROFILE_META: dict[str, dict[str, str]] = {
    "focus": {
        "rel_path": "wiki/me/focus.md",
        "page_id": "me_focus",
        "title": "我目前关注的问题",
        "id_prefix": "foc",
    },
    "methodology": {
        "rel_path": "wiki/me/methodology.md",
        "page_id": "me_methodology",
        "title": "我的方法论",
        "id_prefix": "meth",
    },
    "worldview": {
        "rel_path": "wiki/me/worldview.md",
        "page_id": "me_worldview",
        "title": "我的世界观",
        "id_prefix": "wv",
    },
}

_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+(.+)$")
_BOLD_SPLIT_RE = re.compile(r"^\*\*(.+?)\*\*\s*(?:[：:\-—]\s*(.*))?$")
_PLACEHOLDER_PATTERNS = ("_(暂无)_", "_(请填写", "初始草案", "_(empty)_")


@dataclass(slots=True)
class ProfileCard:
    id: str
    title: str
    detail: str = ""
    bucket: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def strip_citations(text: str) -> str:
    """Remove all [[doc_id@vN#anchor]] citation tokens while preserving line breaks."""
    raw = (text or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""
    cleaned_lines: list[str] = []
    for line in raw.split("\n"):
        cleaned = CITATION_RE.sub("", line)
        cleaned = re.sub(r"[（(]\s*[,，;；、\s]*(?:依据见|参见|见)?\s*[）)]", "", cleaned)
        cleaned = re.sub(r"[，,;；、]*\s*(?:依据见|参见|详情见|见)\s*[。.]?$", "", cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
        cleaned_lines.append(cleaned)
    return "\n".join(cleaned_lines).strip()


def compute_card_hash(title: str, detail: str = "") -> str:
    payload = f"{title.strip()}\n{detail.strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _deterministic_card_id(prefix: str, seed: str, seen_ids: set[str]) -> str:
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
    candidate = f"{prefix}_{digest}"
    seq = 2
    while candidate in seen_ids:
        candidate = f"{prefix}_{digest}_{seq}"
        seq += 1
    seen_ids.add(candidate)
    return candidate


def _normalize_bucket(raw: str) -> str:
    b = (raw or "").strip().lower()
    if b in FOCUS_BUCKETS:
        return b
    return "current_focus"


def _detect_focus_bucket_heading(line: str) -> str | None:
    low = line.strip().lower()
    if not low.startswith("#"):
        return None
    for b in FOCUS_BUCKETS:
        if b in low:
            return b
    if "长期" in low:
        return "long_term"
    if "近期" in low or "高优" in low:
        return "current_focus"
    if "偶发" in low:
        return "occasional"
    if "暂停" in low or "冷处理" in low:
        return "paused"
    return None


def _split_card_text(kind: str, raw_text: str) -> tuple[str, str]:
    clean = strip_citations(raw_text)
    if not clean:
        return "", ""

    if bold_m := _BOLD_SPLIT_RE.match(clean):
        t = bold_m.group(1).strip()
        d = (bold_m.group(2) or "").strip()
        return t, d

    if kind == "focus":
        if " — " in clean:
            left, right = clean.split(" — ", 1)
            if left.strip():
                return left.strip(), right.strip()
        return clean, ""

    # methodology / worldview: split "概念：核心说明" when left header is concise
    for sep in ("：", ": "):
        if sep in clean:
            left, right = clean.split(sep, 1)
            left_s = left.strip().strip("*").strip()
            right_s = right.strip()
            if 2 <= len(left_s) <= 28 and right_s:
                return left_s, right_s
    return clean, ""


def _is_placeholder_line(text: str) -> bool:
    s = text.strip()
    if not s or s in {"暂无", "(暂无)", "-"}:
        return True
    return any(pat in s for pat in _PLACEHOLDER_PATTERNS)


def parse_profile_cards_from_markdown(
    kind: str,
    frontmatter: dict[str, Any],
    body: str,
) -> list[ProfileCard]:
    """Parse structured profile cards from frontmatter['items'] or markdown body."""
    if kind not in PROFILE_META:
        raise ValueError(f"Unsupported profile kind: {kind}")
    prefix = PROFILE_META[kind]["id_prefix"]
    seen_ids: set[str] = set()

    raw_items = frontmatter.get("items")
    if isinstance(raw_items, list):
        cards: list[ProfileCard] = []
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                continue
            title = strip_citations(str(entry.get("title") or ""))
            detail = strip_citations(str(entry.get("detail") or ""))
            if not title or _is_placeholder_line(title):
                continue
            raw_id = str(entry.get("id") or "").strip()
            cid = raw_id if raw_id and raw_id not in seen_ids else _deterministic_card_id(prefix, f"{idx}:{title}", seen_ids)
            seen_ids.add(cid)
            bucket = _normalize_bucket(str(entry.get("bucket") or "")) if kind == "focus" else ""
            cards.append(ProfileCard(id=cid, title=title, detail=detail, bucket=bucket))
        return cards

    # Legacy Markdown without structured frontmatter['items']: parse Markdown body FIRST
    # so any manual edits in focus.md/methodology.md/worldview.md are preserved.
    cards = []
    cur_bucket = "current_focus" if kind == "focus" else ""
    for line in (body or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        if kind == "focus":
            detected = _detect_focus_bucket_heading(stripped)
            if detected is not None:
                cur_bucket = detected
                continue
        if stripped.startswith("#"):
            continue

        m = _BULLET_LINE_RE.match(line)
        if not m:
            continue
        item_text = strip_citations(m.group(1))
        if not item_text or _is_placeholder_line(item_text):
            continue
        title, detail = _split_card_text(kind, item_text)
        if not title or _is_placeholder_line(title):
            continue
        cid = _deterministic_card_id(prefix, f"{cur_bucket}:{title}", seen_ids)
        cards.append(ProfileCard(id=cid, title=title, detail=detail, bucket=cur_bucket if kind == "focus" else ""))

    if not cards and kind == "focus" and isinstance(frontmatter.get("buckets"), dict):
        buckets = frontmatter["buckets"]
        for b in FOCUS_BUCKETS:
            for raw_item in buckets.get(b) or []:
                clean = strip_citations(str(raw_item))
                if not clean or _is_placeholder_line(clean):
                    continue
                title, detail = _split_card_text("focus", clean)
                if not title:
                    continue
                cid = _deterministic_card_id(prefix, f"{b}:{title}", seen_ids)
                cards.append(ProfileCard(id=cid, title=title, detail=detail, bucket=b))

    return cards


def render_profile_markdown(kind: str, cards: list[ProfileCard]) -> str:
    """Render profile cards as clean Markdown with zero [[doc_...]] citations."""
    if kind not in PROFILE_META:
        raise ValueError(f"Unsupported profile kind: {kind}")

    if kind == "focus":
        grouped: dict[str, list[ProfileCard]] = {b: [] for b in FOCUS_BUCKETS}
        for c in cards:
            grouped[_normalize_bucket(c.bucket)].append(c)
        lines = ["# 我目前关注的问题", ""]
        for b in FOCUS_BUCKETS:
            lines.append(f"## {b}（{FOCUS_BUCKET_LABELS[b]}）")
            bucket_cards = grouped[b]
            if not bucket_cards:
                lines.append("- _(暂无)_")
            else:
                for c in bucket_cards:
                    if c.detail.strip():
                        lines.append(f"- {c.title.strip()} — {c.detail.strip()}")
                    else:
                        lines.append(f"- {c.title.strip()}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    heading = PROFILE_META[kind]["title"]
    lines = [f"# {heading}", ""]
    if not cards:
        lines.append("- _(暂无)_")
    else:
        for c in cards:
            t = strip_citations(c.title)
            d = strip_citations(c.detail)
            if d:
                lines.append(f"- **{t}**：{d}")
            else:
                lines.append(f"- **{t}**")
    return "\n".join(lines).rstrip() + "\n"


def sync_focus_items_table(coord: StorageCoordinator, cards: list[ProfileCard]) -> dict[str, list[str]]:
    """Synchronize focus cards into SQLite focus_items and purge invalidated document_focus_tags."""
    now = _utc_now_iso()
    added: list[str] = []
    modified: list[str] = []
    removed: list[str] = []

    with coord.db.connect() as conn:
        existing_rows = {
            str(r["id"]): dict(r)
            for r in conn.execute("SELECT id, title, detail, content_hash FROM focus_items").fetchall()
        }
        desired_ids = {c.id for c in cards}

        for old_id in existing_rows:
            if old_id not in desired_ids:
                conn.execute("DELETE FROM document_focus_tags WHERE focus_id = ?", (old_id,))
                conn.execute("DELETE FROM focus_items WHERE id = ?", (old_id,))
                removed.append(old_id)

        for idx, card in enumerate(cards):
            bucket = _normalize_bucket(card.bucket)
            c_hash = compute_card_hash(card.title, card.detail)
            prev = existing_rows.get(card.id)
            if prev is None:
                conn.execute(
                    """
                    INSERT INTO focus_items(
                        id, title, bucket, detail, sort_order, content_hash,
                        last_classified_hash, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?)
                    """,
                    (card.id, card.title, bucket, card.detail, idx, c_hash, now, now),
                )
                added.append(card.id)
            elif str(prev.get("content_hash") or "") != c_hash:
                conn.execute("DELETE FROM document_focus_tags WHERE focus_id = ?", (card.id,))
                conn.execute(
                    """
                    UPDATE focus_items
                    SET title = ?, bucket = ?, detail = ?, sort_order = ?,
                        content_hash = ?, last_classified_hash = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (card.title, bucket, card.detail, idx, c_hash, now, card.id),
                )
                modified.append(card.id)
            else:
                conn.execute(
                    "UPDATE focus_items SET bucket = ?, sort_order = ? WHERE id = ?",
                    (bucket, idx, card.id),
                )

    return {
        "added": added,
        "modified": modified,
        "removed": removed,
        "changed": [*added, *modified],
    }


def _focus_buckets_dict(cards: list[ProfileCard]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {b: [] for b in FOCUS_BUCKETS}
    for c in cards:
        out[_normalize_bucket(c.bucket)].append(c.title)
    return out


def load_profile_cards(coord: StorageCoordinator, kind: str) -> dict[str, Any]:
    if kind not in PROFILE_META:
        raise ValueError(f"Unsupported profile kind: {kind}")
    meta = PROFILE_META[kind]
    rel_path = meta["rel_path"]
    abs_path = coord.vault_dir / rel_path
    if not abs_path.exists():
        if kind == "focus":
            sync_focus_items_table(coord, [])
        return {
            "kind": kind,
            "exists": False,
            "rel_path": rel_path,
            "status": "missing",
            "title": meta["title"],
            "items": [],
        }

    parsed = parse_markdown_file(abs_path)
    cards = parse_profile_cards_from_markdown(kind, parsed.frontmatter, parsed.body)
    if kind == "focus":
        sync_focus_items_table(coord, cards)

    return {
        "kind": kind,
        "exists": True,
        "rel_path": rel_path,
        "status": str(parsed.frontmatter.get("status") or "draft"),
        "title": str(parsed.frontmatter.get("title") or meta["title"]),
        "items": [c.to_dict() for c in cards],
    }


def save_profile_cards(
    coord: StorageCoordinator,
    kind: str,
    cards: list[ProfileCard],
    *,
    status: str | None = None,
    extra_frontmatter: dict[str, Any] | None = None,
    log_event: tuple[str, str] | None = None,
) -> dict[str, Any]:
    if kind not in PROFILE_META:
        raise ValueError(f"Unsupported profile kind: {kind}")
    meta = PROFILE_META[kind]
    rel_path = meta["rel_path"]
    abs_path = coord.vault_dir / rel_path
    now = _utc_now_iso()

    existing_fm: dict[str, Any] = dict(parse_markdown_file(abs_path).frontmatter) if abs_path.exists() else {}
    normalized: list[ProfileCard] = []
    seen_ids: set[str] = set()
    for idx, c in enumerate(cards):
        t = strip_citations(c.title)
        d = strip_citations(c.detail)
        if not t:
            continue
        cid = c.id.strip() if c.id and c.id.strip() not in seen_ids else _deterministic_card_id(meta["id_prefix"], f"{idx}:{t}", seen_ids)
        seen_ids.add(cid)
        bucket = _normalize_bucket(c.bucket) if kind == "focus" else ""
        normalized.append(ProfileCard(id=cid, title=t, detail=d, bucket=bucket))

    fm: dict[str, Any] = {
        **existing_fm,
        "id": meta["page_id"],
        "title": meta["title"],
        "status": status or str(existing_fm.get("status") or ("active_draft" if kind == "focus" else "draft")),
        "updated_at": now,
        "items": [c.to_dict() for c in normalized],
    }
    fm.setdefault("generated_at", now)
    if kind == "focus":
        fm["buckets"] = _focus_buckets_dict(normalized)
    if extra_frontmatter:
        fm.update(extra_frontmatter)

    rendered_body = render_profile_markdown(kind, normalized)
    commit_label = log_event[1] if log_event else meta["title"]
    diff: dict[str, list[str]] = {"added": [], "modified": [], "removed": [], "changed": []}
    with coord.batch_commit(f"profile({kind}): {commit_label}"):
        coord.save_wiki_page(
            rel_path,
            fm,
            rendered_body,
            validate_refs=False,
            log_event=log_event or (f"profile_{kind}", meta["title"]),
        )
        if kind == "focus":
            diff = sync_focus_items_table(coord, normalized)
        coord.rebuild_index_md()
    return {
        "kind": kind,
        "rel_path": rel_path,
        "status": fm["status"],
        "items": [c.to_dict() for c in normalized],
        "diff": diff,
    }


def add_profile_card(
    coord: StorageCoordinator,
    kind: str,
    *,
    title: str,
    detail: str = "",
    bucket: str = "",
    after_id: str | None = None,
) -> dict[str, Any]:
    clean_title = strip_citations(title)
    if not clean_title:
        raise ValueError("Title cannot be empty")
    clean_detail = strip_citations(detail)
    cur = load_profile_cards(coord, kind)
    cards = [ProfileCard(**item) for item in cur["items"]]
    new_card = ProfileCard(
        id=new_id(f"{PROFILE_META[kind]['id_prefix']}_"),
        title=clean_title,
        detail=clean_detail,
        bucket=_normalize_bucket(bucket) if kind == "focus" else "",
    )
    if after_id:
        idx = next((i for i, c in enumerate(cards) if c.id == after_id), None)
        if idx is not None:
            cards.insert(idx + 1, new_card)
        else:
            cards.append(new_card)
    else:
        cards.append(new_card)

    saved = save_profile_cards(coord, kind, cards, log_event=(f"{kind}_add", clean_title))
    return {"item": new_card.to_dict(), **saved}


def update_profile_card(
    coord: StorageCoordinator,
    kind: str,
    item_id: str,
    *,
    title: str,
    detail: str = "",
    bucket: str | None = None,
) -> dict[str, Any]:
    clean_title = strip_citations(title)
    if not clean_title:
        raise ValueError("Title cannot be empty")
    clean_detail = strip_citations(detail)
    cur = load_profile_cards(coord, kind)
    cards = [ProfileCard(**item) for item in cur["items"]]
    target: ProfileCard | None = None
    for c in cards:
        if c.id == item_id:
            c.title = clean_title
            c.detail = clean_detail
            if kind == "focus" and bucket is not None:
                c.bucket = _normalize_bucket(bucket)
            target = c
            break
    if target is None:
        raise KeyError(f"Profile item not found: {kind}/{item_id}")

    saved = save_profile_cards(coord, kind, cards, log_event=(f"{kind}_update", clean_title))
    return {"item": target.to_dict(), **saved}


def delete_profile_card(coord: StorageCoordinator, kind: str, item_id: str) -> dict[str, Any]:
    cur = load_profile_cards(coord, kind)
    cards = [ProfileCard(**item) for item in cur["items"]]
    remaining = [c for c in cards if c.id != item_id]
    if len(remaining) == len(cards):
        raise KeyError(f"Profile item not found: {kind}/{item_id}")
    saved = save_profile_cards(coord, kind, remaining, log_event=(f"{kind}_delete", item_id))
    return {"deleted_id": item_id, **saved}
