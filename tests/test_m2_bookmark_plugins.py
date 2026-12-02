from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from doraku.daemon.jobs import JobEventBus, JobRunner
from doraku.ingest.cookies import CookieStore
from doraku.ingest.plugins.base import FetchedContent, ItemRef, ListResult, SyncOutcome
from doraku.ingest.plugins.bookmarks import (
    HackerNewsBookmarkPlugin,
    WeiboBookmarkPlugin,
    XBookmarkPlugin,
    YouTubeBookmarkPlugin,
    ZhihuBookmarkPlugin,
    create_bookmark_plugins,
    sync_bookmark_source,
)
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database


def _setup_env(tmp_path: Path):
    vault = tmp_path / "vault"
    runtime = tmp_path / "runtime"
    db = Database(runtime / "state" / "doraku.db")
    db.init_schema()
    coord = StorageCoordinator(vault, runtime, db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(runtime / "logs", mirror_stdout=False)
    store = CookieStore(runtime / "state")
    registry = PluginRegistry(db)
    return vault, runtime, db, coord, logger, store, registry


async def test_zhihu_bookmark_list_fetch_and_collection_filter(tmp_path: Path):
    _, _, db, _, logger, store, registry = _setup_env(tmp_path)
    store.import_netscape_text(".zhihu.com\tTRUE\t/\tTRUE\t2147483647\tz_c0\tZHIHU_SECRET_999\n")

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.rstrip("/").endswith("/api/v4/me"):
            return httpx.Response(200, json={"url_token": "alice"})
        if "/members/alice/collections" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 101, "title": "AI Research"},
                        {"id": 202, "title": "Cooking"},
                    ]
                },
            )
        if "/collections/101/items" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "created": 1733097600,
                            "content": {
                                "id": 9001,
                                "type": "answer",
                                "question": {"title": "LLM 推理成本怎么算"},
                                "author": {"name": "张三"},
                                "url": "https://www.zhihu.com/question/1/answer/9001",
                                "content": "<p>实测单百万 Token 成本下降 40%。</p>",
                            },
                        }
                    ]
                },
            )
        if "/answers/9001/root_comments" in url:
            return httpx.Response(
                200,
                json={"data": [{"author": {"member": {"name": "李四"}}, "content": "反例：长上下文 KV Cache 开销很高"}]},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    plugin = ZhihuBookmarkPlugin(db, store, registry, logger, http_transport=transport)
    registry.register_source(plugin, initial_status="ready")
    registry.update_config("zhihu", {"collection_ids": ["101"]})

    health = await plugin.check_health()
    assert health.status == "ready"
    listed = await plugin.list_new_items(cursor=None)
    assert listed.outcome == SyncOutcome.SUCCESS
    assert len(listed.items) == 1
    assert listed.items[0].external_id == "zhihu:answer:9001"
    assert listed.items[0].metadata.get("collection_id") == "101"

    fetched = await plugin.fetch_item_content(listed.items[0])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "单百万 Token 成本下降" in fetched.body
    assert "KV Cache" in fetched.body


async def test_x_bookmark_auth_expired_and_thread_fetch(tmp_path: Path):
    _, runtime, db, _, logger, store, registry = _setup_env(tmp_path)
    secret_tok = "X_SUPER_SECRET_AUTH_TOKEN_777"
    store.import_netscape_text(
        f"#HttpOnly_.x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\t{secret_tok}\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tX_CSRF_888\n"
    )

    # First verify 401 -> AUTH_EXPIRED and zero secret leakage into JSONL logs
    def expired_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"errors": [{"message": "Unauthorized"}]})

    plugin_401 = XBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(expired_handler))
    res_401 = await plugin_401.list_new_items(cursor=None)
    assert res_401.outcome == SyncOutcome.AUTH_EXPIRED
    log_text = "\n".join(p.read_text(encoding="utf-8") for p in (runtime / "logs").glob("*.jsonl"))
    assert secret_tok not in log_text
    assert "X_CSRF_888" not in log_text

    # Now verify valid bookmark payload parsing
    def ok_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-csrf-token") == "X_CSRF_888"
        return httpx.Response(
            200,
            json={
                "data": {
                    "bookmark_timeline_v2": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        {
                                            "content": {
                                                "itemContent": {
                                                    "tweet_results": {
                                                        "result": {
                                                            "rest_id": "1888001",
                                                            "core": {
                                                                "user_results": {
                                                                    "result": {"legacy": {"screen_name": "karpathy"}}
                                                                }
                                                            },
                                                            "legacy": {
                                                                "full_text": "LLM Wiki keeps raw immutable and compiles topics. https://example.com/wiki",
                                                                "created_at": "Wed Dec 02 01:00:00 +0000 2026",
                                                            },
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                }
            },
        )

    plugin_ok = XBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(ok_handler))
    listed = await plugin_ok.list_new_items(cursor=None)
    assert listed.outcome == SyncOutcome.SUCCESS
    assert len(listed.items) == 1
    assert listed.items[0].url == "https://x.com/karpathy/status/1888001"
    fetched = await plugin_ok.fetch_item_content(listed.items[0])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "LLM Wiki keeps raw immutable" in fetched.body


async def test_weibo_bookmark_favorites_and_longtext(tmp_path: Path):
    _, _, db, _, logger, store, registry = _setup_env(tmp_path)
    store.import_netscape_text(".weibo.com\tTRUE\t/\tTRUE\t2147483647\tSUB\tWEIBO_SUB_SECRET\n")

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "favorites/all_fav" in url:
            return httpx.Response(
                200,
                json={
                    "ok": 1,
                    "data": [
                        {
                            "idstr": "500123",
                            "mblogid": "AbCdEf",
                            "created_at": "2026-12-01",
                            "text_raw": "短摘要...",
                            "isLongText": True,
                            "user": {"screen_name": "科技观察"},
                            "retweeted_status": {"text_raw": "原博：实测 Agent 调度吞吐量翻倍"},
                        }
                    ],
                },
            )
        if "statuses/longtext" in url:
            return httpx.Response(200, json={"ok": 1, "data": {"longTextContent": "完整长微博正文：包含三组压测数据。"}})
        return httpx.Response(404)

    plugin = WeiboBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    listed = await plugin.list_new_items(cursor=None)
    assert listed.outcome == SyncOutcome.SUCCESS
    assert len(listed.items) == 1
    fetched = await plugin.fetch_item_content(listed.items[0])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "完整长微博正文" in fetched.body
    assert "原博：实测 Agent 调度吞吐量翻倍" in fetched.body

    def expired_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": -100, "url": "https://passport.weibo.com/login"})

    plugin_exp = WeiboBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(expired_handler))
    assert (await plugin_exp.list_new_items(cursor=None)).outcome == SyncOutcome.AUTH_EXPIRED


async def test_youtube_bookmark_playlist_and_subtitles_with_timestamps(tmp_path: Path):
    _, _, db, _, logger, store, registry = _setup_env(tmp_path)
    store.import_netscape_text(".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tYT_SID_SECRET\n")

    captured_cmds: list[list[str]] = []

    async def fake_ytdlp(args: list[str]) -> tuple[int, str, str]:
        captured_cmds.append(args)
        if "--flat-playlist" in args:
            # Verify 0600 cookie file was passed
            if "--cookies" in args:
                cf = Path(args[args.index("--cookies") + 1])
                assert stat.S_IMODE(cf.stat().st_mode) == 0o600
            line = json.dumps(
                {
                    "id": "dQw4w9WgXcQ",
                    "title": "Systems Talk on Agents",
                    "channel": "Research Lab",
                    "upload_date": "20261120",
                    "description": "Fallback video description about agent loops.",
                }
            )
            return 0, line + "\n", ""
        return 0, "", ""

    class FakeAgentReach:
        async def run(self, channel: str, action: str, args: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
            if channel == "youtube" and action == "subtitle":
                return {
                    "ok": True,
                    "items": [
                        {
                            "title": "Systems Talk on Agents",
                            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                            "text": "[00:01:15] Agents need verifiable state checkpoints.",
                            "raw": {"lang": "en"},
                        }
                    ],
                }
            return {"ok": False}

    plugin = YouTubeBookmarkPlugin(
        db,
        store,
        registry,
        logger,
        agent_reach=FakeAgentReach(),  # type: ignore[arg-type]
        ytdlp_runner=fake_ytdlp,
    )
    registry.register_source(plugin, initial_status="ready")
    registry.update_config("youtube", {"playlist_ids": ["LL"]})

    listed = await plugin.list_new_items(cursor=None)
    assert listed.outcome == SyncOutcome.SUCCESS
    assert len(listed.items) == 1
    assert listed.items[0].url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    fetched = await plugin.fetch_item_content(listed.items[0])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "[00:01:15]" in fetched.body
    assert "verifiable state checkpoints" in fetched.body

    # Subtitle unavailable -> fallback to description
    class NoSubAgentReach:
        async def run(self, channel: str, action: str, args: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
            raise RuntimeError("no subtitles")

    plugin_nosub = YouTubeBookmarkPlugin(
        db,
        store,
        registry,
        logger,
        agent_reach=NoSubAgentReach(),  # type: ignore[arg-type]
        ytdlp_runner=fake_ytdlp,
    )
    fetched_fb = await plugin_nosub.fetch_item_content(listed.items[0])
    assert fetched_fb.outcome == SyncOutcome.SUCCESS
    assert "Fallback video description" in fetched_fb.body


async def test_hackernews_public_username_and_article_plus_comments(tmp_path: Path):
    _, _, db, _, logger, store, registry = _setup_env(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "news.ycombinator.com/favorites" in url:
            return httpx.Response(200, text='<tr class="athing" id="42001"><a href="https://example.com/post">SQLite WAL Deep Dive</a></tr>')
        if "hacker-news.firebaseio.com/v0/item/42001.json" in url:
            return httpx.Response(
                200,
                json={
                    "id": 42001,
                    "title": "SQLite WAL Deep Dive",
                    "by": "pg",
                    "time": 1733097600,
                    "url": "https://example.com/post",
                    "kids": [42002],
                },
            )
        if "hacker-news.firebaseio.com/v0/item/42002.json" in url:
            return httpx.Response(
                200,
                json={
                    "id": 42002,
                    "by": "db_eng",
                    "text": "WAL checkpoints prevent reader starvation under high write load.",
                },
            )
        if "example.com/post" in url:
            return httpx.Response(
                200,
                text="<html><head><title>SQLite WAL Deep Dive</title></head><body><article><p>SQLite write-ahead logging allows concurrent readers with a single writer reliably.</p></article></body></html>",
            )
        return httpx.Response(404)

    plugin = HackerNewsBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    registry.register_source(plugin, initial_status="ready")
    registry.update_config("hackernews", {"username": "pg"})

    health = await plugin.check_health()
    assert health.status == "ready"
    listed = await plugin.list_new_items(cursor=None)
    assert listed.outcome == SyncOutcome.SUCCESS
    assert len(listed.items) == 1
    fetched = await plugin.fetch_item_content(listed.items[0])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "concurrent readers" in fetched.body
    assert "WAL checkpoints prevent reader starvation" in fetched.body


async def test_sync_bookmark_source_defers_cursor_on_partial_failure(tmp_path: Path):
    _, _, db, coord, logger, store, registry = _setup_env(tmp_path)
    bus = JobEventBus()
    runner = JobRunner(db, logger, bus)

    fail_second = {"flag": True}

    class StubBookmarkPlugin:
        plugin_id = "zhihu"
        display_name = "Zhihu Bookmarks"
        stage = "M2"

        async def check_health(self):
            raise NotImplementedError

        async def list_new_items(self, cursor: str | None) -> ListResult:
            items = [
                ItemRef(
                    external_id="z:2",
                    title="Second Item",
                    url="https://zhihu.com/p/2",
                    source_id="zhihu",
                    metadata={"collector_note": "Saved from AI collection"},
                ),
                ItemRef(
                    external_id="z:1",
                    title="First Item",
                    url="https://zhihu.com/p/1",
                    source_id="zhihu",
                    metadata={"collector_note": "Important baseline"},
                ),
            ]
            if cursor == "z:2":
                return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=cursor)
            return ListResult(outcome=SyncOutcome.SUCCESS, items=items, next_cursor="z:2")

        async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
            if item.external_id == "z:1" and fail_second["flag"]:
                return FetchedContent(
                    outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                    title=item.title,
                    canonical_url=item.url,
                    error="timeout",
                )
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=f"# {item.title}\n\nFull content for {item.external_id}.\n",
                canonical_url=item.url,
                author="tester",
            )

    plugin = StubBookmarkPlugin()
    runner.register_handler(
        "sync_bm",
        lambda ctx: sync_bookmark_source(coord, db, plugin, ctx=ctx),
    )
    job_id = runner.enqueue("sync_bm", {})
    await runner.run_until_idle()

    # z:2 succeeded, z:1 failed -> cursor must NOT be committed yet!
    with db.connect() as conn:
        cursor_row = conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone()
        assert cursor_row is None
        doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        assert doc_count == 1
        disc = conn.execute("SELECT channel, collector_note FROM discoveries").fetchone()
        assert disc["channel"] == "zhihu"
        assert "AI collection" in disc["collector_note"]
        retry_row = conn.execute(
            "SELECT status FROM job_items WHERE job_id = ? AND item_key = 'z:1'", (job_id,)
        ).fetchone()
        assert retry_row["status"] == "retry_pending"

    # Now retry succeeds -> z:1 ingested, z:2 deduplicated (still 2 docs total), cursor advances to z:2!
    fail_second["flag"] = False
    runner.enqueue("sync_bm", {})
    await runner.run_until_idle()

    with db.connect() as conn:
        cursor_row = conn.execute("SELECT cursor_value FROM source_cursors WHERE source_id = 'zhihu'").fetchone()
        assert cursor_row is not None and cursor_row["cursor_value"] == "z:2"
        doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        assert doc_count == 2

    # Factory creates all 5 plugins cleanly
    all_plugins = create_bookmark_plugins(db, store, registry, logger)
    assert [p.plugin_id for p in all_plugins] == ["zhihu", "x", "weibo", "youtube", "hackernews"]
