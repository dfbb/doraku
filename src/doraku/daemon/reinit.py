from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from doraku.config import DorakuConfig
from doraku.storage.coordinator import StorageCoordinator, VaultLockError
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file

_RAW_SUBDIRS_TO_CLEAR = (
    "raw/web",
    "raw/rss",
    "raw/books",
    "raw/uploads",
    "raw/personal",
    "raw/assets",
)

_WIKI_DIRS_TO_CLEAR = (
    "wiki/me/predictions",
    "wiki/topics",
    "wiki/proposals",
)

_WIKI_FILES_TO_REMOVE = (
    "wiki/me/methodology.md",
    "wiki/me/worldview.md",
    "wiki/me/focus.md",
    "wiki/index.md",
    "wiki/log.md",
)

_TABLES_TO_CLEAR = (
    "document_focus_tags",
    "focus_items",
    "pipeline_checkpoints",
    "pipeline_runs",
    "job_phases",
    "job_items",
    "jobs",
    "source_cursors",
    "extraction_snapshots",
    "predictions",
    "proposals",
    "page_links",
    "evidence_clusters",
    "user_feedback",
    "daily_recommendations",
    "ratings",
    "rss_entries",
    "discoveries",
    "doc_blocks",
    "document_versions",
    "documents",
    "search_fts",
)


def _clear_directory(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _reindex_preserved_fts(db: Database, coord: StorageCoordinator) -> tuple[int, int]:
    """Rebuild search_fts entries for preserved skills, viewpoints, and works."""
    with db.connect() as conn:
        wiki_rows = conn.execute(
            """
            SELECT rel_path, page_id, title
            FROM wiki_pages
            WHERE rel_path LIKE 'skills/%' OR rel_path LIKE 'wiki/me/viewpoints/%'
            ORDER BY rel_path
            """
        ).fetchall()
        work_rows = conn.execute(
            "SELECT id, title, source_rel_path FROM works ORDER BY id"
        ).fetchall()

    wiki_count = 0
    for row in wiki_rows:
        rel_path = str(row["rel_path"])
        abs_path = coord.vault_dir / rel_path
        if not abs_path.exists():
            continue
        parsed = parse_markdown_file(abs_path)
        _, fts_scope = coord._classify_wiki_path(rel_path)
        db.upsert_search_fts(
            str(row["page_id"]),
            fts_scope,
            str(row["title"]),
            parsed.body,
        )
        wiki_count += 1

    work_count = 0
    for row in work_rows:
        source_rel = str(row["source_rel_path"] or "")
        if not source_rel:
            continue
        abs_path = coord.vault_dir / source_rel
        if not abs_path.exists():
            continue
        parsed = parse_markdown_file(abs_path)
        db.upsert_search_fts(
            str(row["id"]),
            "works",
            str(row["title"]),
            parsed.body,
        )
        work_count += 1

    return wiki_count, work_count


def reinit_workspace(cfg: DorakuConfig, *, acquire_lock: bool = True) -> dict[str, Any]:
    """Reset crawled/compiled state while preserving config, cookies, skills, works, and viewpoints."""
    db = Database(cfg.db_path)
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db)

    if acquire_lock:
        try:
            coord.acquire_process_lock()
        except VaultLockError as exc:
            raise VaultLockError(
                f"Cannot --reinit while daemon is running (process lock held): {exc}"
            ) from exc

    try:
        db.init_schema()
        coord.git.ensure_repo()
        tag_info = coord.git.tag_current(
            "pre-reinit",
            "Snapshot of old wiki before --reinit",
        )

        for rel in _RAW_SUBDIRS_TO_CLEAR:
            _clear_directory(coord.vault_dir / rel)
        for rel in _WIKI_DIRS_TO_CLEAR:
            _clear_directory(coord.vault_dir / rel)
        for rel in _WIKI_FILES_TO_REMOVE:
            target = coord.vault_dir / rel
            if target.exists():
                target.unlink()

        coord.ensure_vault_layout()

        with db.connect() as conn:
            for table in _TABLES_TO_CLEAR:
                conn.execute(f"DELETE FROM {table}")
            conn.execute(
                """
                DELETE FROM wiki_pages
                WHERE rel_path NOT LIKE 'skills/%'
                  AND rel_path NOT LIKE 'wiki/me/viewpoints/%'
                """
            )
            conn.execute(
                """
                DELETE FROM file_sync_stamps
                WHERE rel_path NOT LIKE 'skills/%'
                  AND rel_path NOT LIKE 'wiki/me/viewpoints/%'
                """
            )
            conn.execute("DELETE FROM sources WHERE plugin_id = 'rss'")
            conn.execute(
                """
                UPDATE sources
                SET health_status = 'unknown',
                    last_error = '',
                    last_synced_at = NULL
                """
            )
            conn.execute(
                """
                UPDATE schedules
                SET last_run_at = NULL,
                    next_run_at = NULL
                """
            )

        db.set_app_state("wizard_completed", "0")
        db.set_app_state("wizard_step", "1")

        preserved_wiki_pages, preserved_works = _reindex_preserved_fts(db, coord)
        coord.rebuild_index_md()
        commit_info = coord.git.commit_all(
            f"reinit: new blank wiki version (previous tagged {tag_info['tag']})",
            allow_empty=True,
        )

        return {
            "reinitialized": True,
            "vault_dir": str(cfg.vault_dir),
            "runtime_dir": str(cfg.runtime_dir),
            "preserved_wiki_pages": preserved_wiki_pages,
            "preserved_works": preserved_works,
            "reinit_tag": tag_info["tag"],
            "previous_commit": tag_info["commit"],
            "new_commit": commit_info["commit"],
        }
    finally:
        if acquire_lock:
            coord.release_process_lock()
