from __future__ import annotations

from pathlib import Path

import pytest

from doraku.storage.coordinator import (
    CitationValidationError,
    StorageCoordinator,
    VAULT_FILENAME_RE,
    VaultLockError,
)
from doraku.storage.db import Database
from doraku.storage.markdown import dump_markdown


def test_process_lock_rejects_second_instance(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    c1 = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    c2 = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    c1.acquire_process_lock()
    try:
        with pytest.raises(VaultLockError):
            c2.acquire_process_lock()
    finally:
        c1.release_process_lock()
    # After release, second coordinator can acquire
    c2.acquire_process_lock()
    c2.release_process_lock()


def test_citation_validation_blocks_hallucinated_anchor(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    coord.save_raw_document(
        "doc_1",
        1,
        "uploads",
        "sample",
        {"id": "doc_1", "title": "Sample", "version": 1, "source_type": "upload"},
        "段落一。",
    )
    saved = coord.save_wiki_page(
        "wiki/topics/t1.md",
        {"id": "topic_1", "title": "T1"},
        "依据见 [[doc_1@v1#p01]]。",
        log_event=("compile", "T1"),
    )
    assert saved.exists()
    with pytest.raises(CitationValidationError):
        coord.save_wiki_page(
            "wiki/topics/t1.md",
            {"id": "topic_1", "title": "T1"},
            "依据见 [[doc_1@v1#p99]]。",
        )

    idx_path = coord.rebuild_index_md()
    assert "T1" in idx_path.read_text(encoding="utf-8")
    log_text = (tmp_path / "vault/wiki/log.md").read_text(encoding="utf-8")
    assert "compile | T1" in log_text


def test_external_edit_creates_history_snapshot_and_preserves_manual_edit(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    p = coord.save_wiki_page(
        "wiki/me/worldview.md",
        {"title": "我的世界观", "status": "confirmed"},
        "旧世界观",
        validate_refs=False,
    )
    p.write_text(
        dump_markdown({"title": "我的世界观", "status": "confirmed"}, "用户在Obsidian改写后的世界观"),
        encoding="utf-8",
    )
    changed = coord.reconcile_external_edits()
    assert "wiki/me/worldview.md" in changed
    assert "Obsidian改写" in p.read_text(encoding="utf-8")
    snapshots = list((tmp_path / "vault/wiki/me/.history").glob("worldview-*.md"))
    assert len(snapshots) == 1
    assert "旧世界观" in snapshots[0].read_text(encoding="utf-8")
    assert len(db.search_fts("Obsidian改写")) == 1


def test_direct_save_wiki_me_backups_history_and_raw_reconcile_keeps_manual_score(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()

    coord.save_wiki_page(
        "wiki/me/focus.md",
        {"title": "关注焦点", "status": "confirmed"},
        "第一版焦点",
        validate_refs=False,
    )
    coord.save_wiki_page(
        "wiki/me/focus.md",
        {"title": "关注焦点", "status": "confirmed"},
        "第二版焦点",
        validate_refs=False,
    )
    focus_snaps = list((tmp_path / "vault/wiki/me/.history").glob("focus-*.md"))
    assert len(focus_snaps) == 1
    assert "第一版焦点" in focus_snaps[0].read_text(encoding="utf-8")

    raw_p = coord.save_raw_document(
        "doc_raw1",
        1,
        "uploads",
        "note",
        {
            "id": "doc_raw1",
            "title": "原始笔记",
            "version": 1,
            "source_type": "upload",
            "rating": {"auto_score": 3, "manual_score": 5, "display_score": 5},
        },
        "初始内容。",
    )
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO ratings(doc_id, auto_score, manual_score, display_score, stance, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("doc_raw1", 3, 5, 5, "agree", "2026-12-02T00:00:00Z"),
        )
    # External editor edits raw file title without changing manual_score
    raw_p.write_text(
        dump_markdown(
            {"id": "doc_raw1", "title": "人工改名笔记", "version": 1, "source_type": "upload"},
            "初始内容加上外部批注。",
        ),
        encoding="utf-8",
    )
    changed = coord.reconcile_external_edits()
    assert VAULT_FILENAME_RE.match(raw_p.name)
    assert any(path.endswith(raw_p.name) for path in changed)
    with db.connect() as conn:
        rating_row = conn.execute(
            "SELECT manual_score, display_score FROM ratings WHERE doc_id = ?",
            ("doc_raw1",),
        ).fetchone()
    assert rating_row["manual_score"] == 5
    assert rating_row["display_score"] == 5
