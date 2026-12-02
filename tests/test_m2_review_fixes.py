from __future__ import annotations

import json
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.daemon.jobs import JobEventBus, JobRunner
from doraku.daemon.scheduler import DaemonScheduler
from doraku.ingest.cookies import CookieStore
from doraku.ingest.plugins.base import AgentReachAdapter, FetchedContent, ItemRef, ListResult, SyncOutcome
from doraku.ingest.plugins.bookmarks import (
    HackerNewsBookmarkPlugin,
    WeiboBookmarkPlugin,
    YouTubeBookmarkPlugin,
    ZhihuBookmarkPlugin,
    sync_bookmark_source,
)
from doraku.ingest.search import ActiveSearchPlugin
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.tui.app import DorakuTuiApp
from doraku.tui.client import DorakuHttpClient


async def test_c1_agent_reach_preserves_stdout_json_error_envelope_for_search_x(tmp_path: Path):
    """C1: real agent-reach writes JSON error envelope to stdout with exit code 1 and empty stderr."""
    fake_bin = tmp_path / "fake-agent-reach"
    fake_bin.write_text(
        "#!/bin/sh\n"
        'printf \'{"schema_version": 1, "ok": false, "error": {"code": "NEED_LOGIN", "message": "twitter login required"}}\\n\'\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    adapter = AgentReachAdapter(tmp_path / "ar-home", logger, binary_path=fake_bin)
    plugin = ActiveSearchPlugin(adapter, logger)

    res = await plugin.search_x("agent harness", limit=3)
    assert res.outcome == SyncOutcome.AUTH_EXPIRED
    assert res.errors and "twitter login required" in res.errors[0]["error"]


async def test_i2_multi_bucket_cursors_do_not_clobber_each_other(tmp_path: Path):
    """I2: YouTube playlists [LL, WL] maintain independent per-bucket cursors."""
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    store = CookieStore(tmp_path / "rt" / "state")
    store.import_netscape_text(".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tYT_TOK\n")
    registry = PluginRegistry(db)

    state = {"wl_extra": False}

    async def fake_ytdlp(args: list[str]) -> tuple[int, str, str]:
        url = args[-1]
        if "list=LL" in url:
            return 0, json.dumps({"id": "ll_1", "title": "LL Video 1", "description": "desc"}) + "\n", ""
        if "list=WL" in url:
            lines = []
            if state["wl_extra"]:
                lines.append(json.dumps({"id": "wl_2", "title": "WL Video 2", "description": "desc"}))
            lines.append(json.dumps({"id": "wl_1", "title": "WL Video 1", "description": "desc"}))
            return 0, "\n".join(lines) + "\n", ""
        return 0, "", ""

    plugin = YouTubeBookmarkPlugin(db, store, registry, logger, ytdlp_runner=fake_ytdlp)
    registry.register_source(plugin, initial_status="ready")
    registry.update_config("youtube", {"playlist_ids": ["LL", "WL"]})

    # Round 1: ingests ll_1 and wl_1
    r1 = await sync_bookmark_source(coord, db, plugin)
    assert r1["ingested"] == 2

    # Round 2: only WL has new wl_2; LL has nothing new
    state["wl_extra"] = True
    r2 = await sync_bookmark_source(coord, db, plugin)
    assert r2["ingested"] == 1

    # Round 3: neither LL nor WL has new items -> must be ZERO_NEW (LL cursor preserved!)
    r3 = await sync_bookmark_source(coord, db, plugin)
    assert r3["outcome"] == SyncOutcome.ZERO_NEW.value
    assert r3["ingested"] == 0


async def test_i3_limit_truncation_defers_cursor_and_weibo_longtext_failure_is_not_swallowed(tmp_path: Path):
    """I3: truncating at limit does not advance cursor; Weibo longtext failure returns CONTENT_FETCH_FAILED."""
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    store = CookieStore(tmp_path / "rt" / "state")
    store.import_netscape_text(".weibo.com\tTRUE\t/\tTRUE\t2147483647\tSUB\tWB_TOK\n")
    registry = PluginRegistry(db)

    class ThreeItemStub:
        plugin_id = "zhihu"
        display_name = "Zhihu"
        stage = "M2"

        async def check_health(self):
            raise NotImplementedError

        async def list_new_items(self, cursor: str | None) -> ListResult:
            return ListResult(
                outcome=SyncOutcome.SUCCESS,
                items=[
                    ItemRef(external_id=f"z:{i}", title=f"T{i}", url=f"https://zhihu.com/p/{i}", source_id="zhihu")
                    for i in (3, 2, 1)
                ],
                next_cursor="z:3",
            )

        async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=f"# {item.title}\n\nBody {item.external_id}\n",
                canonical_url=item.url,
            )

    res = await sync_bookmark_source(coord, db, ThreeItemStub(), limit=2)
    assert res["ingested"] == 2
    with db.connect() as conn:
        row = conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone()
        assert row is None  # Must NOT advance cursor when items were truncated at limit

    # Weibo longtext failure must return CONTENT_FETCH_FAILED instead of silently storing truncated summary
    wb = WeiboBookmarkPlugin(
        db,
        store,
        registry,
        logger,
        http_transport=httpx.MockTransport(lambda req: httpx.Response(500, text="server error")),
    )
    wb_item = ItemRef(
        external_id="weibo:1",
        title="Long post",
        url="https://weibo.com/1/abc",
        source_id="weibo",
        summary="短摘要...",
        metadata={"mblogid": "abc", "is_long_text": True, "text_raw": "短摘要..."},
    )
    fetched = await wb.fetch_item_content(wb_item)
    assert fetched.outcome == SyncOutcome.CONTENT_FETCH_FAILED


async def test_i4_youtube_subtitles_use_ytdlp_cookies_and_preserve_vtt_timestamps(tmp_path: Path):
    """I4: YouTube fetch_item_content extracts VTT via yt-dlp with 0600 cookie file preserving [HH:MM:SS] anchors."""
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    store = CookieStore(tmp_path / "rt" / "state")
    store.import_netscape_text(".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tYT_TOK\n")
    registry = PluginRegistry(db)

    saw_cookies = {"ok": False}

    async def fake_ytdlp(args: list[str]) -> tuple[int, str, str]:
        if "--write-subs" in args:
            assert "--cookies" in args
            cf = Path(args[args.index("--cookies") + 1])
            assert stat.S_IMODE(cf.stat().st_mode) == 0o600
            saw_cookies["ok"] = True
            out_tmpl = args[args.index("-o") + 1]
            out_dir = Path(out_tmpl).parent
            (out_dir / "vid123.en.vtt").write_text(
                "WEBVTT\n\n00:01:23.000 --> 00:01:27.000\nCheckpoints protect state.\n",
                encoding="utf-8",
            )
            return 0, "", ""
        return 0, "", ""

    plugin = YouTubeBookmarkPlugin(db, store, registry, logger, ytdlp_runner=fake_ytdlp)
    item = ItemRef(
        external_id="youtube:vid123",
        title="State Checkpoints",
        url="https://www.youtube.com/watch?v=vid123",
        source_id="youtube",
        metadata={"video_id": "vid123", "description": "fallback"},
    )
    fetched = await plugin.fetch_item_content(item)
    assert saw_cookies["ok"] is True
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "[00:01:23]" in fetched.body
    assert "Checkpoints protect state." in fetched.body


async def test_i5_tui_review_prediction_contract_error_safety_and_close_on_unmount(tmp_path: Path):
    """I5: review_prediction matches PredictionReviewBody (analysis), TUI catches 409/errors and closes client."""
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)

    async with app.router.lifespan_context(app):
        container = app.state.container
        with container.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO predictions(id, title, statement, metrics, conditions, deadline, resolution_rule, confidence, review_status, rel_path, created_at, updated_at)
                VALUES ('pred_tui', 'Test Pred', 'Stmt', 'm', 'c', '2020-01-01', 'rule', 0.8, 'pending', 'wiki/me/predictions/pred_tui.md', '2026-01-01', '2026-01-01')
                """
            )
        container.coord.save_wiki_page(
            "wiki/me/predictions/pred_tui.md",
            {"id": "pred_tui", "title": "Test Pred", "review_status": "pending"},
            "Stmt\n",
            validate_refs=False,
        )

        client = DorakuHttpClient("http://testserver", token=container.session_token, transport=httpx.ASGITransport(app=app))
        reviewed = await client.review_prediction("pred_tui", "hit", "Actual 0.08", analysis="Matches trend")
        assert reviewed["review_status"] == "reviewed"

        tui = DorakuTuiApp(client)
        async with tui.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            # Triggering an action on a non-existent proposal must NOT raise unhandled exception
            tui.selected_proposal_id = "prop_missing"
            res = await tui.act_on_selected_proposal("approve")
            assert res is None
        # Exiting run_test triggers on_unmount -> client must be closed
        assert client._client.is_closed is True


def test_i6_plugin_disable_syncs_sources_and_scheduler_orders_digest_last(tmp_path: Path):
    """I6: disabling a plugin silences degraded source count, and daily_digest queues AFTER daily_rss/bookmarks/search."""
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {app.state.container.session_token}"}
        c = app.state.container
        # Mark zhihu degraded in sources
        with c.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO sources(id, plugin_id, name, url, config_json, enabled, health_status, created_at, updated_at)
                VALUES ('zhihu', 'zhihu', 'Zhihu', '', '{}', 1, 'degraded', '2026-12-01', '2026-12-01')
                """
            )
        assert client.get("/api/v1/health", headers=headers).json()["degraded_sources"] == 1
        # Disable zhihu via API -> sources.enabled must sync to 0 -> degraded_sources becomes 0
        assert client.patch("/api/v1/plugins/zhihu", headers=headers, json={"enabled": False}).status_code == 200
        assert client.get("/api/v1/health", headers=headers).json()["degraded_sources"] == 0

        # Check scheduler execution order: daily_digest must enqueue LAST
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        for name in ("daily_digest", "daily_rss", "daily_bookmarks", "daily_search"):
            c.scheduler.seed_schedule(name, next_run_at=past)
        enqueued_ids = c.scheduler.check_due_schedules()
        enqueued_types = [c.runner.get_job(jid)["job_type"] for jid in enqueued_ids]
        assert enqueued_types[-1] == "daily_digest"
        assert enqueued_types.index("daily_rss") < enqueued_types.index("daily_digest")
        assert enqueued_types.index("daily_search") < enqueued_types.index("daily_digest")


async def test_i7_hn_multi_class_athing_and_x_requires_ct0(tmp_path: Path):
    """I7 & CookieStore: HN matches <tr class='athing submission' id='...'>; X requires both auth_token and ct0."""
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    store = CookieStore(tmp_path / "state")
    registry = PluginRegistry(db)

    # X with auth_token only (missing ct0) must NOT report has_auth=True
    store.import_netscape_text(".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tONLY_AUTH\n")
    assert store.platform_status("x")["has_auth"] is False

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "news.ycombinator.com/favorites" in url:
            return httpx.Response(200, text='<table><tr class="athing submission" id="98765"><td>Title</td></tr></table>')
        if "item/98765.json" in url:
            return httpx.Response(200, json={"id": 98765, "title": "Multi-class HN", "by": "pg", "url": "https://example.com/hn"})
        return httpx.Response(404)

    hn = HackerNewsBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    registry.register_source(hn, initial_status="ready")
    registry.update_config("hackernews", {"username": "pg"})
    listed = await hn.list_new_items(cursor=None)
    assert listed.outcome == SyncOutcome.SUCCESS
    assert len(listed.items) == 1
    assert listed.items[0].external_id == "hn:98765"
