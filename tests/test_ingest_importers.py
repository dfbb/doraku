from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from doraku.ingest.dedup import canonicalize_url, compute_content_hash, ingest_document
from doraku.ingest.files import import_uploaded_file, import_url
from doraku.ingest.personal import (
    extract_filename_metadata,
    import_personal_file,
    parse_interview_blocks,
)
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file


def test_interview_parser_separates_self_interviewer_and_timestamps():
    sample = (
        "张涛：最早喜马拉雅那会大家主要还是听书。\n\n"
        "方汉：这个赛道商业化上限偏低（01:41）。\n\n"
        "00：02:30\n\n"
        "上升阶梯被撕裂了，没有前缀的续段仍属于同一说话人。\n\n"
        "> 引用：某外部报告称2026年成本下降一半。\n\n"
        "张涛: 能胜任吗？\n"
    )
    blocks = parse_interview_blocks(sample, owner_names=["方汉"])
    assert blocks[0].speaker_role == "interviewer" and blocks[0].speaker_name == "张涛"
    assert blocks[1].speaker_role == "self" and blocks[1].speaker_name == "方汉"
    assert blocks[1].timestamp == "00:01:41"
    cont = [b for b in blocks if "上升阶梯" in b.snippet][0]
    assert cont.speaker_role == "self" and cont.timestamp == "00:02:30"
    quoted = [b for b in blocks if "外部报告" in b.snippet][0]
    assert quoted.speaker_role == "quoted"
    assert blocks[-1].speaker_role == "interviewer" and blocks[-1].speaker_name == "张涛"


def test_multi_channel_dedup_keeps_single_doc_and_all_discoveries_and_versions(tmp_path: Path):
    assert (
        canonicalize_url("HTTPS://Example.COM/a/?utm_source=x&fbclid=1&id=2")
        == "https://example.com/a?id=2"
    )
    assert len(compute_content_hash("hello")) == 64

    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()

    r1 = ingest_document(
        coord,
        title="文章A",
        body="完整正文内容",
        source_type="rss",
        channel="rss",
        origin_ref="feed1",
        canonical_url="https://example.com/a?utm_source=x",
    )
    r2 = ingest_document(
        coord,
        title="文章A",
        body="完整正文内容",
        source_type="upload",
        channel="manual_upload",
        origin_ref="upload.md",
        canonical_url="https://example.com/a",
    )
    assert r1.doc_id == r2.doc_id
    assert r2.deduplicated is True
    parsed = parse_markdown_file(tmp_path / "vault" / r1.rel_path)
    assert len(parsed.frontmatter["discoveries"]) == 2

    # Same canonical URL with updated body creates v2 while preserving immutable v1
    r3 = ingest_document(
        coord,
        title="文章A",
        body="完整正文内容（已更新第二版）",
        source_type="rss",
        channel="rss",
        origin_ref="feed1",
        canonical_url="https://example.com/a",
    )
    assert r3.doc_id == r1.doc_id
    assert r3.version == 2
    assert r3.deduplicated is False
    assert (tmp_path / "vault" / r1.rel_path).exists()
    assert (tmp_path / "vault" / r3.rel_path).exists()


def test_import_personal_file_as_skill_preserves_source_link(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()

    caifang_dir = tmp_path / "caifang"
    caifang_dir.mkdir()
    meta = extract_filename_metadata(caifang_dir / "20260417-凤凰网对话方汉采访速记.md")
    assert meta["published_at"] == "2026-04-17"
    assert meta["source_type"] == "personal_interview"

    src = tmp_path / "PPT写作风格指导方针与结构规范.md"
    src.write_text("# PPT 风格\n\n## 规则\n短句为主", encoding="utf-8")
    res = import_personal_file(coord, src, owner_names=["方汉"], import_as_skill=True)
    skill_files = list((tmp_path / "vault/skills").glob("*/SKILL.md"))
    assert len(skill_files) == 1
    assert res.doc_id in skill_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_import_pdf_srt_and_url(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()

    # 1. Create a real 2-page PDF
    pdf_path = tmp_path / "report.pdf"
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text((72, 72), "Page one executive summary about AI dubbing.")
    page2 = doc.new_page()
    page2.insert_text((72, 72), "Page two benchmark metrics and rework hours.")
    doc.save(pdf_path)
    doc.close()

    pdf_res = import_uploaded_file(coord, pdf_path, filename="report.pdf", author="Analyst")
    with db.connect() as conn:
        pdf_blocks = [
            r["block_id"]
            for r in conn.execute(
                "SELECT block_id FROM doc_blocks WHERE doc_id = ? ORDER BY start_line",
                (pdf_res.doc_id,),
            ).fetchall()
        ]
    assert "page=1" in pdf_blocks and "page=2" in pdf_blocks
    assert list((tmp_path / "vault/raw/assets" / pdf_res.doc_id).glob("report.pdf"))

    # 2. Import SRT subtitle file
    srt_path = tmp_path / "talk.srt"
    srt_path.write_text(
        "1\n00:00:01,000 --> 00:00:04,000\n第一句字幕内容。\n\n"
        "2\n00:04:30,000 --> 00:04:35,000\n第二句关键论断。\n",
        encoding="utf-8",
    )
    srt_res = import_uploaded_file(coord, srt_path, filename="talk.srt")
    with db.connect() as conn:
        srt_blocks = conn.execute(
            "SELECT block_id, timestamp FROM doc_blocks WHERE doc_id = ? ORDER BY start_line",
            (srt_res.doc_id,),
        ).fetchall()
    assert any(r["timestamp"] == "00:04:30" for r in srt_blocks)

    # 3. Import URL via custom fetcher
    async def fake_fetch(url: str) -> str:
        return (
            "<html><head><title>Web Deep Dive</title></head>"
            "<body><article><h1>Web Deep Dive</h1>"
            "<p>Substantial article body with concrete data points and analysis about models.</p>"
            "<p>Second paragraph describing engineering tradeoffs in production systems.</p>"
            "</article></body></html>"
        )

    url_res = await import_url(coord, "https://example.org/post?utm_campaign=test", fetcher=fake_fetch)
    assert url_res.deduplicated is False
    parsed = parse_markdown_file(tmp_path / "vault" / url_res.rel_path)
    assert parsed.frontmatter["canonical_url"] == "https://example.org/post"
    assert "concrete data points" in parsed.body
