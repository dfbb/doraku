from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from doraku.config import DorakuConfig, load_config, save_config
from doraku.daemon.reinit import reinit_workspace
from doraku.ingest.cookies import CookieStore
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database


def test_app_state_and_existing_db_wizard_upgrade(tmp_path: Path):
    # Fresh DB -> is_wizard_completed() is False
    db_fresh = Database(tmp_path / "rt_fresh/state/doraku.db")
    db_fresh.init_schema()
    vault_fresh = tmp_path / "vault_fresh"
    vault_fresh.mkdir(parents=True)
    assert db_fresh.is_wizard_completed(vault_fresh) is False
    assert db_fresh.get_app_state("wizard_completed") == ""

    db_fresh.set_app_state("wizard_step", "2")
    assert db_fresh.get_app_state("wizard_step") == "2"
    db_fresh.set_app_state("wizard_completed", "1")
    assert db_fresh.is_wizard_completed(vault_fresh) is True

    # Existing non-empty DB (with 1 document and no app_state row) -> auto-initializes wizard_completed='1'
    db_legacy = Database(tmp_path / "rt_legacy/state/doraku.db")
    db_legacy.init_schema()
    with db_legacy.connect() as conn:
        conn.execute(
            """
            INSERT INTO documents(id, title, source_type, rel_path, created_at, updated_at)
            VALUES ('doc_legacy', 'Legacy Doc', 'upload', 'raw/uploads/legacy.md', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )
    assert db_legacy.get_app_state("wizard_completed") == ""
    assert db_legacy.is_wizard_completed(tmp_path / "vault_legacy") is True
    assert db_legacy.get_app_state("wizard_completed") == "1"

    # Existing vault with methodology.md and no app_state row -> auto-initializes wizard_completed='1'
    db_vault = Database(tmp_path / "rt_vault/state/doraku.db")
    db_vault.init_schema()
    vault_legacy = tmp_path / "vault_me"
    (vault_legacy / "wiki" / "me").mkdir(parents=True)
    (vault_legacy / "wiki" / "me" / "methodology.md").write_text("# Method\n", encoding="utf-8")
    assert db_vault.is_wizard_completed(vault_legacy) is True
    assert db_vault.get_app_state("wizard_completed") == "1"


def test_reinit_preserves_config_cookies_works_viewpoints_skills_and_clears_crawl(tmp_path: Path):
    cfg = DorakuConfig(
        vault_dir=tmp_path / "vault",
        runtime_dir=tmp_path / "rt",
        owner_names=["Alice"],
        personal_docs_dir="/tmp/my_personal_docs",
    )
    save_config(cfg)

    # Cookies
    future_exp = int(time.time()) + 86400
    cookie_store = CookieStore(cfg.state_dir)
    cookie_store.import_netscape_text(
        f".zhihu.com\tTRUE\t/\tTRUE\t{future_exp}\tz_c0\tabc123\n",
        platform="zhihu",
    )

    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db)
    coord.ensure_vault_layout()

    # Preserved skill
    coord.save_wiki_page(
        "skills/custom/SKILL.md",
        {"id": "skill_custom", "name": "custom", "title": "Custom Skill"},
        "Custom skill writing instructions for tests.",
        validate_refs=False,
    )

    # Preserved viewpoint
    coord.save_wiki_page(
        "wiki/me/viewpoints/vp1.md",
        {"id": "vp_1", "title": "Viewpoint One", "current_version": 1, "status": "active"},
        "Core viewpoint body text preserved across reinit.",
        validate_refs=False,
    )

    # Preserved work
    work_file = cfg.vault_dir / "works" / "w1" / "deck.md"
    work_file.parent.mkdir(parents=True, exist_ok=True)
    work_file.write_text("---\ntitle: Deck One\n---\n\nPreserved deck content.\n", encoding="utf-8")

    now = "2026-12-01T00:00:00Z"
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at)
            VALUES ('vp_1', 'Viewpoint One', 1, 'active', '[]', 'wiki/me/viewpoints/vp1.md', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO viewpoint_versions(viewpoint_id, version, statement, conditions, effective_from, created_at)
            VALUES ('vp_1', 1, 'Statement one', '', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO works(id, work_type, title, status, dir_rel_path, source_rel_path, created_at, updated_at)
            VALUES ('w1', 'speech_ppt', 'Deck One', 'draft', 'works/w1', 'works/w1/deck.md', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO work_citations(work_id, ref_type, target_id, target_version, anchor)
            VALUES ('w1', 'viewpoint', 'vp_1', 1, 'statement')
            """
        )
        conn.execute(
            """
            INSERT INTO chat_sessions(id, title, model, created_at, updated_at)
            VALUES ('cs_1', 'Session 1', 'claude-sonnet-5-5', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO chat_messages(id, session_id, role, content, created_at)
            VALUES ('cm_1', 'cs_1', 'user', 'Hello', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO plugins_state(plugin_id, display_name, stage, enabled, status, updated_at)
            VALUES ('zhihu', 'Zhihu', 'M2', 1, 'ready', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO schedules(name, cron_expr, timezone, last_run_at, last_run_date, next_run_at, enabled, updated_at)
            VALUES ('daily_rss', '30 7 * * *', 'Asia/Shanghai', ?, '2026-12-01', ?, 1, ?)
            """,
            (now, now, now),
        )

    # Crawled / compiled artifacts to clear
    coord.save_raw_document(
        "doc_web_1",
        1,
        "web",
        "web-sample",
        {"id": "doc_web_1", "title": "Web Sample", "version": 1, "source_type": "zhihu"},
        "Crawled web body paragraph.",
    )
    asset_file = cfg.vault_dir / "raw" / "assets" / "doc_web_1" / "img_01.png"
    asset_file.parent.mkdir(parents=True, exist_ok=True)
    asset_file.write_bytes(b"pngdata")
    (cfg.vault_dir / "raw" / "rss" / "old.md").write_text("old rss", encoding="utf-8")
    (cfg.vault_dir / "raw" / "personal" / "notes" / "old.md").write_text("old personal", encoding="utf-8")

    coord.save_wiki_page(
        "wiki/topics/ai.md",
        {"id": "topic_ai", "title": "AI Topic"},
        "Topic body [[doc_web_1@v1#p01]].",
        log_event=("compile", "AI Topic"),
    )
    coord.save_wiki_page(
        "wiki/me/methodology.md",
        {"id": "me_methodology", "title": "Methodology"},
        "Old methodology.",
        validate_refs=False,
    )
    coord.save_wiki_page(
        "wiki/me/worldview.md",
        {"id": "me_worldview", "title": "Worldview"},
        "Old worldview.",
        validate_refs=False,
    )
    coord.save_wiki_page(
        "wiki/me/focus.md",
        {"id": "me_focus", "title": "Focus"},
        "Old focus.",
        validate_refs=False,
    )
    coord.save_wiki_page(
        "wiki/me/predictions/pred1.md",
        {"id": "pred_1", "title": "Pred 1"},
        "Old prediction.",
        validate_refs=False,
    )
    coord.save_wiki_page(
        "wiki/proposals/prop1.md",
        {"id": "prop_1", "title": "Prop 1"},
        "Old proposal.",
        validate_refs=False,
    )

    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO sources(id, plugin_id, name, url, enabled, health_status, last_error, last_synced_at, created_at, updated_at)
            VALUES ('src_rss_1', 'rss', 'Feed 1', 'https://example.com/rss', 1, 'ok', '', ?, ?, ?)
            """,
            (now, now, now),
        )
        conn.execute(
            """
            INSERT INTO sources(id, plugin_id, name, url, enabled, health_status, last_error, last_synced_at, created_at, updated_at)
            VALUES ('src_zhihu', 'zhihu', 'Zhihu', '', 1, 'error', 'expired cookie', ?, ?, ?)
            """,
            (now, now, now),
        )
        conn.execute(
            """
            INSERT INTO source_cursors(source_id, cursor_value, updated_at)
            VALUES ('src_zhihu', 'cursor_123', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO rss_entries(id, source_id, source_name, external_id, title, url, canonical_url, discovered_at, updated_at)
            VALUES ('re_1', 'src_rss_1', 'Feed 1', 'ext_1', 'Title', 'https://example.com/1', 'https://example.com/1', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO jobs(id, job_type, status, created_at, updated_at)
            VALUES ('job_1', 'daily_rss', 'done', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_runs(id, kind, status, created_at, updated_at)
            VALUES ('run_1', 'onboarding', 'completed', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO pipeline_checkpoints(run_id, lane, stage, item_key, status, updated_at)
            VALUES ('run_1', 'crawl', 'crawl_item', 'zhihu:1', 'done', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO ratings(doc_id, auto_score, updated_at)
            VALUES ('doc_web_1', 4, ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO extraction_snapshots(doc_id, doc_hash, prompt_ver, model, extracted_json, created_at)
            VALUES ('doc_web_1', 'abc', 'v1', 'deepseek-flash', '{}', ?)
            """,
            (now,),
        )
        conn.execute(
            """
            INSERT INTO proposals(id, proposal_type, title, proposed_statement, rel_path, created_at, updated_at)
            VALUES ('prop_1', 'viewpoint_new', 'Prop 1', 'Stmt', 'wiki/proposals/prop1.md', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO predictions(id, title, statement, deadline, rel_path, created_at, updated_at)
            VALUES ('pred_1', 'Pred 1', 'Stmt', '2027-01-01', 'wiki/me/predictions/pred1.md', ?, ?)
            """,
            (now, now),
        )

    db.set_app_state("wizard_completed", "1")
    db.set_app_state("wizard_step", "3")

    summary = reinit_workspace(cfg)
    assert isinstance(summary, dict)
    assert str(summary.get("reinit_tag") or "").startswith("pre-reinit-")
    assert summary.get("new_commit")
    assert (cfg.vault_dir / ".git").exists()
    assert coord.git.has_changes() is False
    tags = [t["name"] for t in coord.git.list_tags()]
    assert summary["reinit_tag"] in tags

    # Assert preserved
    reloaded_cfg = load_config(cfg.runtime_dir)
    assert reloaded_cfg.owner_names == ["Alice"]
    assert reloaded_cfg.personal_docs_dir == "/tmp/my_personal_docs"
    assert len(CookieStore(cfg.state_dir).get_platform_cookies("zhihu")) == 1
    assert (cfg.vault_dir / "skills" / "custom" / "SKILL.md").exists()
    assert work_file.exists()
    assert (cfg.vault_dir / "wiki" / "me" / "viewpoints" / "vp1.md").exists()

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM viewpoints").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM viewpoint_versions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM works").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM work_citations").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM plugins_state").fetchone()[0] == 1

        sched = conn.execute("SELECT last_run_at, next_run_at FROM schedules WHERE name = 'daily_rss'").fetchone()
        assert sched is not None
        assert sched["last_run_at"] is None
        assert sched["next_run_at"] is None

        zhihu_src = conn.execute("SELECT health_status, last_error, last_synced_at FROM sources WHERE id = 'src_zhihu'").fetchone()
        assert zhihu_src is not None
        assert zhihu_src["health_status"] == "unknown"
        assert zhihu_src["last_error"] == ""
        assert zhihu_src["last_synced_at"] is None

        wiki_rels = {r[0] for r in conn.execute("SELECT rel_path FROM wiki_pages").fetchall()}
        assert wiki_rels == {"skills/custom/SKILL.md", "wiki/me/viewpoints/vp1.md"}

        stamp_rels = {r[0] for r in conn.execute("SELECT rel_path FROM file_sync_stamps").fetchall()}
        assert stamp_rels == {"skills/custom/SKILL.md", "wiki/me/viewpoints/vp1.md"}

        # Assert cleared
        for tbl in (
            "document_focus_tags",
            "focus_items",
            "documents",
            "document_versions",
            "doc_blocks",
            "discoveries",
            "rss_entries",
            "ratings",
            "daily_recommendations",
            "user_feedback",
            "evidence_clusters",
            "page_links",
            "proposals",
            "predictions",
            "extraction_snapshots",
            "source_cursors",
            "jobs",
            "job_items",
            "job_phases",
            "pipeline_runs",
            "pipeline_checkpoints",
        ):
            assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, f"Expected {tbl} cleared"

        assert conn.execute("SELECT COUNT(*) FROM sources WHERE plugin_id = 'rss'").fetchone()[0] == 0

    assert len(db.search_fts("Custom skill writing", scope="skills")) == 1
    assert len(db.search_fts("Core viewpoint body", scope="wiki/me")) == 1
    assert db.search_fts("Crawled web body") == []

    # Assert cleared directories are empty & exist, deleted files gone
    assert (cfg.vault_dir / "raw" / "web").is_dir() and list((cfg.vault_dir / "raw" / "web").iterdir()) == []
    assert (cfg.vault_dir / "raw" / "assets").is_dir() and list((cfg.vault_dir / "raw" / "assets").iterdir()) == []
    assert (cfg.vault_dir / "raw" / "rss").is_dir() and list((cfg.vault_dir / "raw" / "rss").iterdir()) == []
    assert (cfg.vault_dir / "wiki" / "topics").is_dir() and list((cfg.vault_dir / "wiki" / "topics").iterdir()) == []
    assert (cfg.vault_dir / "wiki" / "proposals").is_dir() and list((cfg.vault_dir / "wiki" / "proposals").iterdir()) == []
    assert (cfg.vault_dir / "wiki" / "me" / "predictions").is_dir() and list((cfg.vault_dir / "wiki" / "me" / "predictions").iterdir()) == []
    assert not (cfg.vault_dir / "wiki" / "me" / "methodology.md").exists()
    assert not (cfg.vault_dir / "wiki" / "me" / "worldview.md").exists()
    assert not (cfg.vault_dir / "wiki" / "me" / "focus.md").exists()
    assert not (cfg.vault_dir / "wiki" / "log.md").exists()
    assert (cfg.vault_dir / "wiki" / "index.md").exists()

    # Assert app_state reset
    assert db.get_app_state("wizard_completed") == "0"
    assert db.get_app_state("wizard_step") == "1"


def test_reinit_refuses_when_daemon_lock_held(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db)
    coord.ensure_vault_layout()
    coord.save_raw_document(
        "doc_keep",
        1,
        "uploads",
        "keep-me",
        {"id": "doc_keep", "title": "Keep Me", "version": 1, "source_type": "upload"},
        "Do not delete while running.",
    )

    coord.acquire_process_lock()
    try:
        with pytest.raises(RuntimeError, match=r"(?i)(lock|running|daemon)"):
            reinit_workspace(cfg, acquire_lock=True)
    finally:
        coord.release_process_lock()

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_cli_parses_reinit_flag_on_serve_and_service_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from doraku.daemon import cli as cli_mod

    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    events: list[str] = []

    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(cli_mod, "reinit_workspace", lambda c: events.append("reinit") or {"ok": True})
    monkeypatch.setattr(cli_mod, "create_app", lambda c: events.append("create_app") or object())
    monkeypatch.setattr(cli_mod.uvicorn, "run", lambda app, **kw: events.append("uvicorn"))
    monkeypatch.setattr(cli_mod, "start_service", lambda c, ctl_script: events.append("start_service") or {"running": True})

    rc1 = cli_mod.main(["serve", "--reinit"])
    assert rc1 == 0
    assert events == ["reinit", "create_app", "uvicorn"]

    events.clear()
    rc2 = cli_mod.main(["service", "start", "--reinit"])
    assert rc2 == 0
    assert events == ["reinit", "start_service"]

    with pytest.raises(SystemExit):
        cli_mod.main(["service", "stop", "--reinit"])


def test_reinit_then_seed_default_schedules_restores_next_run_at(tmp_path: Path):
    from datetime import datetime, timedelta
    from doraku.daemon.jobs import JobEventBus, JobRunner
    from doraku.daemon.scheduler import DaemonScheduler
    from doraku.observability.logger import StructuredLogger

    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    save_config(cfg)
    db = Database(cfg.db_path)
    db.init_schema()
    logger = StructuredLogger(cfg.logs_dir, mirror_stdout=False)
    runner = JobRunner(db, logger, JobEventBus())

    sched = DaemonScheduler(db, runner)
    sched.seed_default_schedules()

    reinit_workspace(cfg, acquire_lock=False)
    with db.connect() as conn:
        rows_after_reinit = conn.execute("SELECT name, next_run_at FROM schedules").fetchall()
        assert len(rows_after_reinit) == 4
        assert all(r["next_run_at"] is None for r in rows_after_reinit)

    DaemonScheduler(db, runner).seed_default_schedules()
    with db.connect() as conn:
        rows_after_seed = {
            str(r["name"]): r["next_run_at"]
            for r in conn.execute("SELECT name, next_run_at FROM schedules").fetchall()
        }
    expected = {"daily_rss", "daily_bookmarks", "daily_search", "daily_digest"}
    assert set(rows_after_seed.keys()) == expected
    for name in expected:
        assert isinstance(rows_after_seed[name], str) and rows_after_seed[name].strip() != ""

    # Confirm schedules actually fire when due after re-seeding
    earliest = min(datetime.fromisoformat(str(v)) for v in rows_after_seed.values())
    enqueued = DaemonScheduler(db, runner).check_due_schedules(now=earliest + timedelta(seconds=1))
    assert len(enqueued) == 4
