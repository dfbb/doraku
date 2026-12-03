from __future__ import annotations

import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import pymupdf
import trafilatura
from bs4 import BeautifulSoup
from ebooklib import ITEM_DOCUMENT, epub

from doraku.ingest.dedup import IngestResult, ingest_document
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.markdown import BlockRecord, index_markdown_blocks, new_id

_SRT_TS_RE = re.compile(r"(\d{2}:\d{2}:\d{2})[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")
_VTT_TS_RE = re.compile(r"(?:(\d{2}):)?(\d{2}:\d{2})\.\d{3}\s*-->\s*(?:\d{2}:)?\d{2}:\d{2}\.\d{3}")
_AUDIO_VIDEO_EXTS = frozenset({".mp3", ".m4a", ".wav", ".ogg", ".flac", ".mp4", ".mov", ".mkv", ".webm"})


def _parse_pdf(file_path: Path) -> tuple[str, list[BlockRecord]]:
    doc = pymupdf.open(str(file_path))
    body_lines: list[str] = []
    blocks: list[BlockRecord] = []
    try:
        for page_idx, page in enumerate(doc, start=1):
            raw_text = (page.get_text("text") or "").strip()
            heading = f"## Page {page_idx}"
            start_line = len(body_lines) + 1
            body_lines.append(heading)
            if raw_text:
                body_lines.extend(raw_text.splitlines())
            end_line = len(body_lines)
            body_lines.append("")
            blocks.append(
                BlockRecord(
                    block_id=f"page={page_idx}",
                    start_line=start_line,
                    end_line=end_line,
                    snippet=(raw_text or heading)[:240],
                    locator_type="page",
                )
            )
    finally:
        doc.close()
    return "\n".join(body_lines).strip() + "\n", blocks


def _parse_epub(file_path: Path) -> tuple[str, list[BlockRecord]]:
    book = epub.read_epub(str(file_path))
    body_lines: list[str] = []
    blocks: list[BlockRecord] = []
    ch_idx = 0
    for item in book.get_items_of_type(ITEM_DOCUMENT):
        soup = BeautifulSoup(item.get_content(), "html.parser")
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all(["h1", "h2", "h3", "p"])]
        paragraphs = [p for p in paragraphs if p]
        if not paragraphs:
            continue
        ch_idx += 1
        body_lines.append(f"## Chapter {ch_idx}")
        body_lines.append("")
        for p_idx, para in enumerate(paragraphs, start=1):
            start_line = len(body_lines) + 1
            body_lines.append(para)
            end_line = len(body_lines)
            body_lines.append("")
            blocks.append(
                BlockRecord(
                    block_id=f"ch{ch_idx:02d}:p{p_idx:02d}",
                    start_line=start_line,
                    end_line=end_line,
                    snippet=para[:240],
                    locator_type="chapter_paragraph",
                )
            )
    body = "\n".join(body_lines).strip() + "\n"
    return body, blocks


def _parse_subtitles(text: str) -> tuple[str, list[BlockRecord]]:
    lines = text.replace("\r\n", "\n").splitlines()
    body_lines: list[str] = []
    blocks: list[BlockRecord] = []
    current_ts: str | None = None
    cue_buf: list[str] = []
    seq = 0

    def flush() -> None:
        nonlocal seq, cue_buf, current_ts
        content = " ".join(part.strip() for part in cue_buf if part.strip()).strip()
        if not content:
            cue_buf = []
            return
        seq += 1
        ts = current_ts or "00:00:00"
        start_line = len(body_lines) + 1
        body_lines.append(f"[{ts}] {content}")
        end_line = len(body_lines)
        body_lines.append("")
        blocks.append(
            BlockRecord(
                block_id=f"p{seq:02d}",
                start_line=start_line,
                end_line=end_line,
                snippet=content[:240],
                timestamp=ts,
                locator_type="timestamp",
            )
        )
        cue_buf = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if stripped == "WEBVTT" or stripped.isdigit():
            continue
        m_srt = _SRT_TS_RE.search(stripped)
        if m_srt:
            flush()
            current_ts = m_srt.group(1)
            continue
        m_vtt = _VTT_TS_RE.search(stripped)
        if m_vtt:
            flush()
            hh = m_vtt.group(1) or "00"
            current_ts = f"{hh}:{m_vtt.group(2)}"
            continue
        cue_buf.append(stripped)
    flush()
    return "\n".join(body_lines).strip() + "\n", blocks


def import_uploaded_file(
    coord: StorageCoordinator,
    file_path: Path,
    *,
    filename: str,
    author: str = "",
    source_type: str = "upload",
    is_self: bool = False,
) -> IngestResult:
    src = Path(file_path)
    ext = Path(filename).suffix.lower()
    title = Path(filename).stem
    doc_id = new_id("doc_")
    attachments: list[str] = []

    def copy_asset() -> str:
        asset_dir = coord.vault_dir / "raw" / "assets" / doc_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        dest = asset_dir / Path(filename).name
        shutil.copy2(src, dest)
        rel = dest.relative_to(coord.vault_dir).as_posix()
        attachments.append(rel)
        return rel

    if ext == ".pdf":
        copy_asset()
        body, blocks = _parse_pdf(src)
        resolved_type = "book" if source_type == "upload" else source_type
    elif ext == ".epub":
        copy_asset()
        body, blocks = _parse_epub(src)
        resolved_type = "book"
    elif ext in {".srt", ".vtt"}:
        copy_asset()
        body, blocks = _parse_subtitles(src.read_text(encoding="utf-8", errors="replace"))
        resolved_type = source_type
    elif ext in _AUDIO_VIDEO_EXTS:
        asset_rel = copy_asset()
        body = f"# {title}\n\nMedia attachment archived at `{asset_rel}` (transcription optional).\n"
        blocks = index_markdown_blocks(body)
        resolved_type = source_type
    else:
        body = src.read_text(encoding="utf-8", errors="replace")
        blocks = index_markdown_blocks(body)
        resolved_type = source_type

    if is_self:
        for blk in blocks:
            blk.speaker_role = "self"
            if author:
                blk.speaker_name = author

    return ingest_document(
        coord,
        title=title,
        body=body,
        source_type=resolved_type,
        channel="manual_upload",
        origin_ref=filename,
        author=author,
        is_self=is_self,
        blocks=blocks,
        attachments=attachments,
        doc_id_override=doc_id,
    )


async def _default_fetch_html(url: str) -> str:
    async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
        resp = await client.get(url, headers={"User-Agent": "Doraku/0.1 (+https://local)"})
        resp.raise_for_status()
        return resp.text


async def import_url(
    coord: StorageCoordinator,
    url: str,
    *,
    fetcher: Callable[[str], Awaitable[str]] | None = None,
    agent_reach: Any | None = None,
) -> IngestResult:
    fetch_fn = fetcher or _default_fetch_html
    title = url
    extracted = ""
    fetch_error: Exception | None = None

    try:
        html = await fetch_fn(url)
        soup = BeautifulSoup(html, "html.parser")
        title_tag = soup.find("title")
        title = title_tag.get_text(" ", strip=True) if title_tag else url
        extracted = trafilatura.extract(html, output_format="markdown", include_links=True) or ""
        if len(extracted.strip()) < 40:
            article = soup.find("article") or soup.find("main") or soup.body
            extracted = article.get_text("\n\n", strip=True) if article else soup.get_text("\n\n", strip=True)
    except Exception as exc:
        fetch_error = exc

    if len(extracted.strip()) < 40 and agent_reach is not None:
        ar_res = await agent_reach.run_cli(["read", url])
        if int(ar_res.get("returncode", 1)) == 0 and str(ar_res.get("stdout") or "").strip():
            extracted = str(ar_res["stdout"]).strip()
            first_line = extracted.splitlines()[0].strip()
            if first_line.startswith("#"):
                title = first_line.lstrip("#").strip() or title
            fetch_error = None

    if fetch_error is not None and not extracted.strip():
        raise fetch_error

    return ingest_document(
        coord,
        title=title,
        body=(extracted.strip() or title) + "\n",
        source_type="web",
        channel="manual_url",
        origin_ref=url,
        canonical_url=url,
    )
