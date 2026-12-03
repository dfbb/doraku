from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    current_version INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    is_self INTEGER NOT NULL DEFAULT 0,
    published_at TEXT,
    occasion TEXT NOT NULL DEFAULT '',
    canonical_url TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    evidence_cluster_id TEXT,
    validity_period TEXT NOT NULL DEFAULT '',
    rel_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_canonical_url ON documents(canonical_url);
CREATE INDEX IF NOT EXISTS idx_documents_content_hash ON documents(content_hash);
CREATE INDEX IF NOT EXISTS idx_documents_is_self ON documents(is_self);

CREATE TABLE IF NOT EXISTS document_versions (
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (doc_id, version),
    FOREIGN KEY (doc_id) REFERENCES documents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS doc_blocks (
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    block_id TEXT NOT NULL,
    locator_type TEXT NOT NULL DEFAULT 'paragraph',
    speaker_role TEXT,
    speaker_name TEXT,
    timestamp TEXT,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    snippet TEXT NOT NULL,
    PRIMARY KEY (doc_id, version, block_id),
    FOREIGN KEY (doc_id, version) REFERENCES document_versions(doc_id, version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_doc_blocks_role ON doc_blocks(doc_id, version, speaker_role);

CREATE TABLE IF NOT EXISTS discoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    origin_ref TEXT NOT NULL DEFAULT '',
    collector_note TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (doc_id) REFERENCES documents(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_discoveries_doc_id ON discoveries(doc_id);

CREATE TABLE IF NOT EXISTS evidence_clusters (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    canonical_doc_id TEXT,
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ratings (
    doc_id TEXT PRIMARY KEY,
    auto_score INTEGER,
    auto_reason TEXT NOT NULL DEFAULT '',
    profile_name TEXT NOT NULL DEFAULT '',
    manual_score INTEGER,
    display_score INTEGER,
    stance TEXT NOT NULL DEFAULT 'unmarked',
    rated_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (doc_id) REFERENCES documents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS daily_recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rec_date TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    rank_order INTEGER NOT NULL,
    topic_key TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    bucket TEXT NOT NULL DEFAULT 'primary',
    score REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    UNIQUE(rec_date, doc_id),
    FOREIGN KEY (doc_id) REFERENCES documents(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_daily_recs_date ON daily_recommendations(rec_date, rank_order);

CREATE TABLE IF NOT EXISTS user_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT,
    topic_key TEXT NOT NULL DEFAULT '',
    feedback_type TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wiki_pages (
    rel_path TEXT PRIMARY KEY,
    page_id TEXT NOT NULL,
    page_type TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS page_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_rel_path TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    target_doc_id TEXT,
    target_version INTEGER,
    target_block_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_page_links_from ON page_links(from_rel_path);
CREATE INDEX IF NOT EXISTS idx_page_links_target ON page_links(target_doc_id);

CREATE TABLE IF NOT EXISTS extraction_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    doc_hash TEXT NOT NULL,
    prompt_ver TEXT NOT NULL,
    model TEXT NOT NULL,
    extracted_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(doc_hash, prompt_ver, model)
);

CREATE TABLE IF NOT EXISTS file_sync_stamps (
    rel_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    last_snapshot_text TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS viewpoints (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    current_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    topic_ids_json TEXT NOT NULL DEFAULT '[]',
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS viewpoint_versions (
    viewpoint_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    statement TEXT NOT NULL,
    conditions TEXT NOT NULL DEFAULT '',
    effective_from TEXT NOT NULL,
    supersedes_version INTEGER,
    revision_reason TEXT NOT NULL DEFAULT '',
    trigger_proposal_id TEXT,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    PRIMARY KEY (viewpoint_id, version),
    FOREIGN KEY (viewpoint_id) REFERENCES viewpoints(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    proposal_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    target_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    old_statement TEXT NOT NULL DEFAULT '',
    proposed_statement TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    applied_methods_json TEXT NOT NULL DEFAULT '[]',
    model_inference_steps TEXT NOT NULL DEFAULT '',
    strongest_counter TEXT NOT NULL DEFAULT '',
    scope_conditions TEXT NOT NULL DEFAULT '',
    verification_plan TEXT NOT NULL DEFAULT '',
    resulting_version INTEGER,
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);

CREATE TABLE IF NOT EXISTS predictions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    statement TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,
    quality_score INTEGER,
    metrics TEXT NOT NULL DEFAULT '',
    conditions TEXT NOT NULL DEFAULT '',
    deadline TEXT NOT NULL,
    resolution_rule TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'pending',
    review_outcome TEXT NOT NULL DEFAULT '',
    actual_result TEXT NOT NULL DEFAULT '',
    analysis TEXT NOT NULL DEFAULT '',
    missing_data TEXT NOT NULL DEFAULT '',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_predictions_deadline ON predictions(review_status, deadline);

CREATE TABLE IF NOT EXISTS works (
    id TEXT PRIMARY KEY,
    work_type TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    skill_name TEXT NOT NULL DEFAULT '',
    audience TEXT NOT NULL DEFAULT '',
    duration_min INTEGER,
    dir_rel_path TEXT NOT NULL,
    source_rel_path TEXT NOT NULL,
    notes_rel_path TEXT NOT NULL DEFAULT '',
    pptx_rel_path TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_citations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id TEXT NOT NULL,
    ref_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_version INTEGER,
    anchor TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (work_id) REFERENCES works(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_work_citations_target ON work_citations(ref_type, target_id);

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    plugin_id TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    health_status TEXT NOT NULL DEFAULT 'unknown',
    last_error TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_cursors (
    source_id TEXT PRIMARY KEY,
    cursor_value TEXT NOT NULL DEFAULT '',
    etag TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    dedup_key TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_msg TEXT NOT NULL DEFAULT '',
    progress_current INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_dedup ON jobs(dedup_key, status);

CREATE TABLE IF NOT EXISTS job_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    current_phase TEXT NOT NULL DEFAULT 'discovered',
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, item_key),
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS job_phases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    item_key TEXT NOT NULL,
    phase TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, item_key, phase),
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS schedules (
    name TEXT PRIMARY KEY,
    cron_expr TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    last_run_at TEXT,
    last_run_date TEXT,
    next_run_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    context_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS plugins_state (
    plugin_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'M1',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'ready',
    config_json TEXT NOT NULL DEFAULT '{}',
    last_check_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    doc_id UNINDEXED,
    scope UNINDEXED,
    title,
    body,
    tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS rss_entries (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    author TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    summary TEXT NOT NULL DEFAULT '',
    ingested_doc_id TEXT,
    status TEXT NOT NULL DEFAULT 'listed',
    discovered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rss_entries_published ON rss_entries(status, published_at DESC, discovered_at DESC);

CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    crawl_total INTEGER NOT NULL DEFAULT 0,
    crawl_done INTEGER NOT NULL DEFAULT 0,
    crawl_failed INTEGER NOT NULL DEFAULT 0,
    compile_total INTEGER NOT NULL DEFAULT 0,
    compile_done INTEGER NOT NULL DEFAULT 0,
    compile_failed INTEGER NOT NULL DEFAULT 0,
    current_stage TEXT NOT NULL DEFAULT '',
    error_msg TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_checkpoints (
    run_id TEXT NOT NULL,
    lane TEXT NOT NULL,
    stage TEXT NOT NULL,
    item_key TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    error_msg TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, stage, item_key),
    FOREIGN KEY (run_id) REFERENCES pipeline_runs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pipeline_cp_run_lane ON pipeline_checkpoints(run_id, lane, status);

CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL,
    schema_name TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    tps REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_run ON llm_usage(run_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at DESC);

CREATE TABLE IF NOT EXISTS focus_items (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    bucket TEXT NOT NULL DEFAULT 'current_focus',
    detail TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL DEFAULT '',
    last_classified_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_focus_tags (
    doc_id TEXT NOT NULL,
    focus_id TEXT NOT NULL,
    focus_title TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    reason TEXT NOT NULL DEFAULT '',
    classified_at TEXT NOT NULL,
    PRIMARY KEY (doc_id, focus_id),
    FOREIGN KEY (doc_id) REFERENCES documents(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_doc_focus_tags_focus ON document_focus_tags(focus_id);
CREATE INDEX IF NOT EXISTS idx_doc_focus_tags_doc ON document_focus_tags(doc_id);
"""


def _escape_fts5_phrase(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Backfill legacy generic 'bookmark' source_type to the concrete discovery channel.
            conn.execute(
                """
                UPDATE documents
                SET source_type = (
                    SELECT CASE
                        WHEN disc.channel LIKE 'search_%' THEN substr(disc.channel, 8)
                        ELSE disc.channel
                    END
                    FROM discoveries disc
                    WHERE disc.doc_id = documents.id
                      AND disc.channel IN ('zhihu', 'weibo', 'x', 'youtube', 'hackernews', 'search_x')
                    ORDER BY disc.id ASC
                    LIMIT 1
                )
                WHERE source_type = 'bookmark'
                  AND EXISTS (
                    SELECT 1 FROM discoveries disc
                    WHERE disc.doc_id = documents.id
                      AND disc.channel IN ('zhihu', 'weibo', 'x', 'youtube', 'hackernews', 'search_x')
                  )
                """
            )

    def upsert_search_fts(self, doc_id: str, scope: str, title: str, body: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM search_fts WHERE doc_id = ? AND scope = ?",
                (doc_id, scope),
            )
            conn.execute(
                "INSERT INTO search_fts(doc_id, scope, title, body) VALUES (?, ?, ?, ?)",
                (doc_id, scope, title, body),
            )

    def search_fts(
        self,
        query: str,
        scope: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if not cleaned:
            return []
        compact = "".join(cleaned.split())
        with self.connect() as conn:
            if len(compact) < 3:
                like_pat = f"%{cleaned}%"
                if scope:
                    rows = conn.execute(
                        """
                        SELECT doc_id, scope, title, substr(body, 1, 200) AS snippet
                        FROM search_fts
                        WHERE scope = ? AND (title LIKE ? OR body LIKE ?)
                        LIMIT ?
                        """,
                        (scope, like_pat, like_pat, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT doc_id, scope, title, substr(body, 1, 200) AS snippet
                        FROM search_fts
                        WHERE title LIKE ? OR body LIKE ?
                        LIMIT ?
                        """,
                        (like_pat, like_pat, limit),
                    ).fetchall()
            else:
                fts_expr = _escape_fts5_phrase(cleaned)
                if scope:
                    rows = conn.execute(
                        """
                        SELECT doc_id, scope, title,
                               snippet(search_fts, 3, '[', ']', '...', 24) AS snippet
                        FROM search_fts
                        WHERE search_fts MATCH ? AND scope = ?
                        ORDER BY rank
                        LIMIT ?
                        """,
                        (fts_expr, scope, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT doc_id, scope, title,
                               snippet(search_fts, 3, '[', ']', '...', 24) AS snippet
                        FROM search_fts
                        WHERE search_fts MATCH ?
                        ORDER BY rank
                        LIMIT ?
                        """,
                        (fts_expr, limit),
                    ).fetchall()
        return [dict(r) for r in rows]

    def get_app_state(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return default
        return str(row["value"])

    def set_app_state(self, key: str, value: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO app_state(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )

    def is_wizard_completed(self, vault_dir: Path | None = None) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key = 'wizard_completed'"
            ).fetchone()
            if row is not None:
                return str(row["value"]).strip() == "1"

            doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

        has_methodology = (
            vault_dir is not None
            and (Path(vault_dir) / "wiki" / "me" / "methodology.md").exists()
        )
        if doc_count > 0 or has_methodology:
            self.set_app_state("wizard_completed", "1")
            return True
        return False
