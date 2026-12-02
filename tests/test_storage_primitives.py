from __future__ import annotations

from pathlib import Path

from doraku.storage.db import Database
from doraku.storage.markdown import (
    BlockRecord,
    ParsedMarkdown,
    atomic_write_text,
    dump_markdown,
    index_markdown_blocks,
    new_id,
    parse_markdown_file,
)


def test_chinese_space_path_and_fts_short_and_long_queries(tmp_path: Path):
    vault = tmp_path / "我的 知识库" / "doraku vault"
    db = Database(tmp_path / "运行 状态" / "doraku.db")
    db.init_schema()
    p = vault / "raw" / "uploads" / "2026" / "doc_1-测试 文档.md"
    sha = atomic_write_text(
        p,
        dump_markdown(
            {"id": "doc_1", "title": "AI短剧出海实测"},
            "第一段讲多语言配音。\n\n第二段讲返工工时。",
        ),
    )
    assert len(sha) == 64
    parsed = parse_markdown_file(p)
    assert isinstance(parsed, ParsedMarkdown)
    assert parsed.frontmatter["id"] == "doc_1"
    assert parsed.frontmatter["title"] == "AI短剧出海实测"
    blocks = index_markdown_blocks(parsed.body)
    assert [b.block_id for b in blocks] == ["p01", "p02"]
    assert blocks[0].start_line == 1
    assert blocks[1].start_line == 3
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO search_fts(doc_id, scope, title, body) VALUES (?, ?, ?, ?)",
            ("doc_1", "raw", "AI短剧出海实测", parsed.body),
        )
    assert len(db.search_fts("多语言配音")) == 1
    assert len(db.search_fts("短剧")) == 1  # <3 chars falls back to LIKE
    assert len(db.search_fts("短剧", scope="raw")) == 1
    assert len(db.search_fts("短剧", scope="wiki")) == 0


def test_database_schema_pragmas_and_all_tables(tmp_path: Path):
    db = Database(tmp_path / "state" / "doraku.db")
    db.init_schema()

    expected_tables = {
        "documents",
        "document_versions",
        "doc_blocks",
        "discoveries",
        "evidence_clusters",
        "ratings",
        "daily_recommendations",
        "user_feedback",
        "wiki_pages",
        "page_links",
        "extraction_snapshots",
        "file_sync_stamps",
        "viewpoints",
        "viewpoint_versions",
        "proposals",
        "predictions",
        "works",
        "work_citations",
        "sources",
        "source_cursors",
        "jobs",
        "job_items",
        "job_phases",
        "schedules",
        "chat_sessions",
        "chat_messages",
        "plugins_state",
        "search_fts",
    }

    with db.connect() as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'virtual table')"
            ).fetchall()
        }

    assert journal.lower() == "wal"
    assert fk == 1
    assert busy >= 5000
    assert expected_tables.issubset(tables)


def test_new_id_and_block_indexing_keeps_markdown_clean():
    id1 = new_id("doc_")
    id2 = new_id("doc_")
    assert id1.startswith("doc_")
    assert len(id1) >= 16
    assert id1 != id2

    body = "# 标题一\n\n普通段落第一行\n普通段落第二行\n\n```python\nx = 1\n\ny = 2\n```\n\n结尾段落。"
    blocks = index_markdown_blocks(body)
    assert len(blocks) == 4
    assert all(isinstance(b, BlockRecord) for b in blocks)
    assert [b.block_id for b in blocks] == ["p01", "p02", "p03", "p04"]
    assert blocks[0].start_line == 1 and blocks[0].end_line == 1
    assert blocks[1].start_line == 3 and blocks[1].end_line == 4
    assert blocks[2].start_line == 6 and blocks[2].end_line == 10
    assert blocks[3].start_line == 12 and blocks[3].end_line == 12
    assert "<!--" not in dump_markdown({"id": id1}, body)
