from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from ulid import ULID

_HEADING_RE = re.compile(r"^#{1,6}\s+")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")


@dataclass(slots=True)
class ParsedMarkdown:
    frontmatter: dict[str, Any]
    body: str


@dataclass(slots=True)
class BlockRecord:
    block_id: str
    start_line: int
    end_line: int
    snippet: str
    speaker_role: str | None = None
    speaker_name: str | None = None
    timestamp: str | None = None
    locator_type: str = "paragraph"


def new_id(prefix: str) -> str:
    """Generate a monotonic ULID-based stable identifier with the given prefix."""
    return f"{prefix}{str(ULID()).lower()}"


def parse_markdown_text(text: str) -> ParsedMarkdown:
    normalized = text.replace("\r\n", "\n")
    if normalized.startswith("---\n"):
        end_idx = normalized.find("\n---", 4)
        if end_idx != -1:
            after_marker = end_idx + 4
            if after_marker == len(normalized) or normalized[after_marker] == "\n":
                fm_raw = normalized[4:end_idx]
                body = normalized[after_marker + 1 :] if after_marker < len(normalized) else ""
                body = body.lstrip("\n")
                loaded = yaml.safe_load(fm_raw)
                fm = loaded if isinstance(loaded, dict) else {}
                return ParsedMarkdown(frontmatter=fm, body=body)
    return ParsedMarkdown(frontmatter={}, body=normalized)


def parse_markdown_file(path: Path) -> ParsedMarkdown:
    return parse_markdown_text(Path(path).read_text(encoding="utf-8"))


def dump_markdown(frontmatter: dict[str, Any], body: str) -> str:
    clean_body = body.replace("\r\n", "\n")
    if not frontmatter:
        return clean_body
    fm_yaml = yaml.safe_dump(
        frontmatter,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).rstrip("\n")
    if clean_body and not clean_body.endswith("\n"):
        clean_body += "\n"
    return f"---\n{fm_yaml}\n---\n\n{clean_body}" if clean_body else f"---\n{fm_yaml}\n---\n"


def atomic_write_text(path: Path, text: str) -> str:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()

    fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", suffix=".md", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return digest


def index_markdown_blocks(body: str) -> list[BlockRecord]:
    """Deterministically index Markdown blocks (p01, p02, ...) without mutating body text."""
    lines = body.replace("\r\n", "\n").split("\n")
    blocks: list[BlockRecord] = []
    idx = 0
    total = len(lines)
    seq = 0

    def emit(start_0: int, end_0: int, locator_type: str = "paragraph") -> None:
        nonlocal seq
        chunk_lines = lines[start_0 : end_0 + 1]
        snippet = "\n".join(chunk_lines).strip()
        if not snippet:
            return
        seq += 1
        blocks.append(
            BlockRecord(
                block_id=f"p{seq:02d}",
                start_line=start_0 + 1,
                end_line=end_0 + 1,
                snippet=snippet[:240],
                locator_type=locator_type,
            )
        )

    while idx < total:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue

        fence_match = _FENCE_RE.match(line.strip())
        if fence_match:
            fence_char = fence_match.group(1)[0]
            fence_len = len(fence_match.group(1))
            start = idx
            idx += 1
            while idx < total:
                stripped = lines[idx].strip()
                if stripped.startswith(fence_char * fence_len) and stripped.strip(fence_char) == "":
                    break
                idx += 1
            end = min(idx, total - 1)
            emit(start, end, locator_type="code")
            idx = end + 1
            continue

        if _HEADING_RE.match(line):
            emit(idx, idx, locator_type="heading")
            idx += 1
            continue

        start = idx
        idx += 1
        while idx < total:
            cur = lines[idx]
            if not cur.strip() or _HEADING_RE.match(cur) or _FENCE_RE.match(cur.strip()):
                break
            idx += 1
        emit(start, idx - 1, locator_type="paragraph")

    return blocks
