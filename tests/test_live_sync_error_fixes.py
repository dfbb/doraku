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
