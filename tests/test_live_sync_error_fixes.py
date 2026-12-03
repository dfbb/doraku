from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.ingest.cookies import CookieStore
from doraku.ingest.plugins.base import SyncOutcome
from doraku.ingest.plugins.bookmarks import (
    WeiboBookmarkPlugin,
    XBookmarkPlugin,
    ZhihuBookmarkPlugin,
)
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.db import Database


def _setup(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    store = CookieStore(tmp_path / "state")
    registry = PluginRegistry(db)
    return db, logger, store, registry


async def test_zhihu_uses_people_collections_and_handles_html_404(tmp_path: Path):
    db, logger, store, registry = _setup(tmp_path)
    store.import_netscape_text(".zhihu.com\tTRUE\t/\tTRUE\t2147483647\tz_c0\tZHIHU_TOK\n")

    def live_like_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.rstrip("/").endswith("/api/v4/me"):
            return httpx.Response(200, json={"url_token": "alice"})
        # Real Zhihu returns 404 HTML for /members/{ut}/collections
        if "/members/alice/collections" in url:
            return httpx.Response(
                404,
                headers={"content-type": "text/html; charset=UTF-8"},
                text="<html><title>404: Not Found</title><body>404: Not Found</body></html>",
            )
        if "/people/alice/collections" in url:
            return httpx.Response(200, json={"data": [{"id": 764912880, "title": "Tech Notes"}]})
        if "/collections/764912880/items" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "created": 1733097600,
                            "content": {
                                "id": 555,
                                "type": "article",
                                "title": "Real Zhihu Article",
                                "updated": 1733097600,
                                "author": {"name": "Author A"},
                                "url": "https://zhuanlan.zhihu.com/p/555",
                                "content": "<p>Body text</p>",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(404, text="<html>404</html>")

    plugin = ZhihuBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(live_like_handler))
    res = await plugin.list_new_items(cursor=None)
    assert res.outcome == SyncOutcome.SUCCESS
    assert len(res.items) == 1
    assert res.items[0].title == "Real Zhihu Article"
    assert res.items[0].published_at == "2024-12-02"

    # Also test all-404 HTML -> clear HTTP 404 error (never JSONDecodeError)
    def all_404_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).rstrip("/").endswith("/api/v4/me"):
            return httpx.Response(200, json={"url_token": "alice"})
        return httpx.Response(404, headers={"content-type": "text/html"}, text="<html>404</html>")

    p404 = ZhihuBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(all_404_handler))
    res404 = await p404.list_new_items(cursor=None)
    assert res404.outcome == SyncOutcome.CONTENT_FETCH_FAILED
    assert "404" in res404.errors[0]["error"]
    assert "Expecting value" not in res404.errors[0]["error"]


async def test_weibo_parses_dict_data_status_shape_with_total(tmp_path: Path):
    db, logger, store, registry = _setup(tmp_path)
    store.import_netscape_text(".weibo.com\tTRUE\t/\tTRUE\t2147483647\tSUB\tWB_TOK\n")

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": 1,
                "count": 1,
                "total_page": 1,
                "data": {
                    "total_number": 1,
                    "status": [
                        {
                            "idstr": "500999",
                            "mblogid": "XyZ123",
                            "created_at": "Wed Dec 02 10:00:00 +0800 2026",
                            "text_raw": "真实微博收藏条目正文内容",
                            "isLongText": False,
                            "user": {"idstr": "42", "screen_name": "博主甲"},
                        }
                    ],
                },
            },
        )

    plugin = WeiboBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    res = await plugin.list_new_items(cursor=None)
    assert res.outcome == SyncOutcome.SUCCESS
    assert len(res.items) == 1
    assert res.items[0].external_id == "weibo:500999"
    assert res.items[0].author == "博主甲"


async def test_x_logs_actionable_warning_on_graphql_404(tmp_path: Path):
    db, logger, store, registry = _setup(tmp_path)
    store.import_netscape_text(
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tX_AUTH_SECRET\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tX_CT0_SECRET\n"
    )
    plugin = XBookmarkPlugin(
        db,
        store,
        registry,
        logger,
        http_transport=httpx.MockTransport(lambda req: httpx.Response(404, text='{"message":"Query not found"}\n')),
    )
    res = await plugin.list_new_items(cursor=None)
    assert res.outcome == SyncOutcome.CONTENT_FETCH_FAILED
    assert "graphql_bookmarks_query_id" in res.errors[0]["error"]
    logs = "\n".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs").glob("*.jsonl"))
    assert "X_AUTH_SECRET" not in logs
    assert "X_CT0_SECRET" not in logs
    assert "graphql_bookmarks_query_id" in logs


def test_onboarding_cold_start_succeeds_gracefully_without_personal_docs(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        c = app.state.container
        headers = {"Authorization": f"Bearer {c.session_token}"}
        start = client.post("/api/v1/onboarding/start", headers=headers)
        assert start.status_code == 200
        job_id = start.json()["job_id"]
        asyncio.run(c.runner.run_until_idle())

        job = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
        assert job["status"] == "succeeded", job
        assert job["result"]["personal_docs_found"] == 0
        assert (cfg.vault_dir / "wiki" / "me" / "methodology.md").exists()
        assert (cfg.vault_dir / "wiki" / "me" / "worldview.md").exists()
        assert (cfg.vault_dir / "wiki" / "me" / "focus.md").exists()


async def test_weibo_syncs_likes_and_favorites_with_bucket_cursors(tmp_path: Path):
    import json

    db, logger, store, registry = _setup(tmp_path)
    store.import_netscape_text(".weibo.com\tTRUE\t/\tTRUE\t2147483647\tSUB\tWB_TOK\n")

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "m.weibo.cn/api/config" in url:
            return httpx.Response(200, json={"ok": 1, "data": {"uid": "123456"}})
        if "favorites/all_fav" in url:
            return httpx.Response(
                200,
                json={
                    "ok": 1,
                    "data": {
                        "status": [
                            {
                                "idstr": "5001",
                                "mblogid": "FavOne",
                                "text_raw": "收藏并点赞的微博",
                                "isLongText": False,
                                "user": {"idstr": "11", "screen_name": "博主一"},
                            }
                        ]
                    },
                },
            )
        if "statuses/likelist" in url:
            assert req.url.params.get("uid") == "123456"
            return httpx.Response(
                200,
                json={
                    "ok": 1,
                    "data": {
                        "list": [
                            {
                                "idstr": "5001",
                                "mblogid": "FavOne",
                                "text_raw": "收藏并点赞的微博",
                                "isLongText": False,
                                "user": {"idstr": "11", "screen_name": "博主一"},
                            },
                            {
                                "idstr": "6002",
                                "mblogid": "LikeTwo",
                                "text_raw": "点赞长微博摘要...",
                                "isLongText": True,
                                "user": {"idstr": "22", "screen_name": "博主二"},
                            },
                        ]
                    },
                },
            )
        if "statuses/longtext" in url and req.url.params.get("id") == "LikeTwo":
            return httpx.Response(
                200,
                json={"ok": 1, "data": {"longTextContent": "这是点赞长微博的完整正文内容。"}},
            )
        return httpx.Response(404)

    plugin = WeiboBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    res = await plugin.list_new_items(cursor=None)
    assert res.outcome == SyncOutcome.SUCCESS
    assert [it.external_id for it in res.items] == ["weibo:5001", "weibo:6002"]
    assert res.items[1].metadata["collector_note"] == "Weibo like"
    cursors = json.loads(res.next_cursor or "{}")
    assert cursors == {"favorites": "weibo:5001", "likes": "weibo:5001"}

    fetched = await plugin.fetch_item_content(res.items[1])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "这是点赞长微博的完整正文内容。" in fetched.body


async def test_x_discovers_live_likes_and_bookmarks_and_extracts_article_and_note_tweet(tmp_path: Path):
    import json

    db, logger, store, registry = _setup(tmp_path)
    store.import_netscape_text(
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tX_AUTH_SECRET\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tX_CT0_SECRET\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\ttwid\tu%3D999888\n"
    )
    home_html = (
        '<html><script src="https://abs.twimg.com/responsive-web/client-web/main.abc12345a.js"></script>'
        '<script>var a={82214:"shared~bundle.BookmarkFolders~bundle.Bookmarks~bundle.History"};'
        'var b={82214:"deadbeef12345678"};</script></html>'
    )
    main_js = (
        'e.exports={queryId:"LIVE_LIKES_QID",operationName:"Likes",operationType:"query",'
        'metadata:{featureSwitches:["articles_preview_enabled","longform_notetweets_inline_media_enabled"]}};'
    )
    bm_js = (
        'e.exports={queryId:"LIVE_BM_QID",operationName:"Bookmarks",operationType:"query",'
        'metadata:{featureSwitches:["responsive_web_graphql_exclude_directive_enabled"]}};'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://x.com/home":
            assert "authorization" not in {k.lower() for k in req.headers}
            return httpx.Response(200, headers={"content-type": "text/html"}, text=home_html)
        if "main.abc12345a.js" in url:
            return httpx.Response(200, text=main_js)
        if "shared~bundle.BookmarkFolders~bundle.Bookmarks~bundle.History.deadbeef12345678a.js" in url:
            return httpx.Response(200, text=bm_js)
        if "/LIVE_LIKES_QID/Likes" in url:
            variables = json.loads(req.url.params["variables"])
            toggles = json.loads(req.url.params["fieldToggles"])
            assert variables["userId"] == "999888"
            assert toggles.get("withArticlePlainText") is True
            return httpx.Response(
                200,
                json={
                    "data": {
                        "user": {
                            "result": {
                                "timeline": {
                                    "timeline": {
                                        "instructions": [
                                            {
                                                "entries": [
                                                    {
                                                        "entryId": "tweet-101",
                                                        "content": {
                                                            "itemContent": {
                                                                "tweet_results": {
                                                                    "result": {
                                                                        "rest_id": "101",
                                                                        "core": {
                                                                            "user_results": {
                                                                                "result": {"core": {"screen_name": "alice"}}
                                                                            }
                                                                        },
                                                                        "legacy": {
                                                                            "full_text": "https://t.co/short",
                                                                            "created_at": "Wed Dec 02 01:00:00 +0000 2026",
                                                                        },
                                                                        "article": {
                                                                            "article_results": {
                                                                                "result": {
                                                                                    "title": "Deep X Article Title",
                                                                                    "plain_text": "Full long-form X Article body paragraph.",
                                                                                }
                                                                            }
                                                                        },
                                                                    }
                                                                }
                                                            }
                                                        },
                                                    },
                                                    {
                                                        "entryId": "tweet-102",
                                                        "content": {
                                                            "itemContent": {
                                                                "tweet_results": {
                                                                    "result": {
                                                                        "rest_id": "102",
                                                                        "core": {
                                                                            "user_results": {
                                                                                "result": {"core": {"screen_name": "bob"}}
                                                                            }
                                                                        },
                                                                        "legacy": {
                                                                            "full_text": "Truncated...",
                                                                            "created_at": "Wed Dec 02 02:00:00 +0000 2026",
                                                                        },
                                                                        "note_tweet": {
                                                                            "note_tweet_results": {
                                                                                "result": {"text": "Complete untruncated note tweet body here."}
                                                                            }
                                                                        },
                                                                    }
                                                                }
                                                            }
                                                        },
                                                    },
                                                ]
                                            }
                                        ]
                                    }
                                }
                            }
                        }
                    }
                },
            )
        if "/LIVE_BM_QID/Bookmarks" in url:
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
                                                "entryId": "tweet-201",
                                                "content": {
                                                    "itemContent": {
                                                        "tweet_results": {
                                                            "result": {
                                                                "rest_id": "201",
                                                                "core": {
                                                                    "user_results": {
                                                                        "result": {"core": {"screen_name": "carol"}}
                                                                    }
                                                                },
                                                                "legacy": {"full_text": "Bookmarked insight tweet."},
                                                            }
                                                        }
                                                    }
                                                },
                                            }
                                        ]
                                    }
                                ]
                            }
                        }
                    }
                },
            )
        return httpx.Response(404, text='{"message":"Query not found"}')

    plugin = XBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    res = await plugin.list_new_items(cursor=None)
    assert res.outcome == SyncOutcome.SUCCESS
    by_id = {it.external_id: it for it in res.items}
    assert set(by_id.keys()) == {"x:tweet:101", "x:tweet:102", "x:tweet:201"}
    assert by_id["x:tweet:101"].author == "@alice"
    assert by_id["x:tweet:101"].url == "https://x.com/alice/status/101"
    assert by_id["x:tweet:101"].title == "Deep X Article Title"
    assert "Full long-form X Article body paragraph." in (await plugin.fetch_item_content(by_id["x:tweet:101"])).body
    assert "Complete untruncated note tweet body here." in (await plugin.fetch_item_content(by_id["x:tweet:102"])).body
    assert json.loads(res.next_cursor or "{}") == {"bookmarks": "x:tweet:201", "likes": "x:tweet:101"}


async def test_sync_bookmark_source_reports_content_fetch_failed_as_degraded(tmp_path: Path):
    from doraku.ingest.plugins.bookmarks import sync_bookmark_source
    from doraku.storage.coordinator import StorageCoordinator

    db, logger, store, registry = _setup(tmp_path)
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    store.import_netscape_text(
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tTOK\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tCT0\n"
    )
    plugin = XBookmarkPlugin(
        db,
        store,
        registry,
        logger,
        http_transport=httpx.MockTransport(lambda req: httpx.Response(404, text='{"message":"Query not found"}')),
    )
    summary = await sync_bookmark_source(coord, db, plugin)
    assert summary["outcome"] == SyncOutcome.CONTENT_FETCH_FAILED.value
    assert summary["errors"]
    with db.connect() as conn:
        row = conn.execute("SELECT health_status, last_error FROM sources WHERE id = 'x'").fetchone()
    assert row["health_status"] == "degraded"
    assert row["last_error"]


async def test_run_cold_start_synthesis_never_raises_no_self_blocks(tmp_path: Path):
    from doraku.ingest.dedup import ingest_document
    from doraku.ingest.files import import_uploaded_file
    from doraku.ingest.personal import import_personal_file
    from doraku.llm.cold_start import run_cold_start_synthesis
    from doraku.storage.coordinator import StorageCoordinator
    from doraku.storage.markdown import parse_markdown_file

    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()

    class ExplodingRouter:
        async def complete_json(self, *args, **kwargs):
            raise AssertionError("LLM must not be invoked when zero self-authored blocks exist")

    # 1) Only external bookmark docs -> must NOT raise ValueError; seeds focus.md clues cleanly
    ingest_document(
        coord,
        title="AI Agent Architecture Bookmark",
        body="External analysis body.",
        source_type="bookmark",
        channel="zhihu",
        origin_ref="https://zhuanlan.zhihu.com/p/1",
        is_self=False,
    )
    drafts = await run_cold_start_synthesis(coord, ExplodingRouter())  # type: ignore[arg-type]
    assert drafts["methodology"].exists()
    assert drafts["worldview"].exists()
    assert drafts["focus"].exists()
    focus_body = parse_markdown_file(drafts["focus"]).body
    assert "AI Agent Architecture Bookmark" in focus_body

    # 2) Uploaded personal interview whose speaker doesn't match owner_names -> still does NOT raise
    (tmp_path / "vault" / "wiki" / "me" / "methodology.md").unlink()
    iv_file = tmp_path / "20261202-访谈.md"
    iv_file.write_text("主持人：你怎么看大模型？\n\n嘉宾：保持长期主义。\n", encoding="utf-8")
    import_personal_file(coord, iv_file, owner_names=["未匹配姓名"])
    drafts2 = await run_cold_start_synthesis(coord, ExplodingRouter())  # type: ignore[arg-type]
    meth_body = parse_markdown_file(drafts2["methodology"]).body
    assert "发言人" in meth_body or "别名" in meth_body

    # 3) import_uploaded_file with is_self=True marks blocks speaker_role='self'
    note_file = tmp_path / "self_note.md"
    note_file.write_text("这是我自己写的复盘笔记。\n", encoding="utf-8")
    res_up = import_uploaded_file(coord, note_file, filename="self_note.md", author="方汉", is_self=True)
    with db.connect() as conn:
        roles = [
            r["speaker_role"]
            for r in conn.execute("SELECT speaker_role FROM doc_blocks WHERE doc_id = ?", (res_up.doc_id,)).fetchall()
        ]
    assert roles and all(r == "self" for r in roles)

    # 4) personal_interview without any speaker prefixes marks blocks as 'self'
    iv_plain = tmp_path / "20261203-访谈整理.md"
    iv_plain.write_text("第一段纯整理稿，没有冒号发言人前缀。\n\n第二段观点总结。\n", encoding="utf-8")
    res_iv = import_personal_file(coord, iv_plain, owner_names=[])
    with db.connect() as conn:
        iv_roles = [
            r["speaker_role"]
            for r in conn.execute("SELECT speaker_role FROM doc_blocks WHERE doc_id = ?", (res_iv.doc_id,)).fetchall()
        ]
    assert iv_roles and all(r == "self" for r in iv_roles)
