from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.ingest.cookies import CookieStore
from doraku.ingest.dedup import ingest_document
from doraku.ingest.plugins.base import SyncOutcome
from doraku.ingest.plugins.bookmarks import ZhihuBookmarkPlugin, sync_bookmark_source
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def test_zhihu_pin_list_content_images_links_and_source_channel(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(tmp_path / "rt/logs", mirror_stdout=False)
    store = CookieStore(tmp_path / "rt/state")
    registry = PluginRegistry(db)
    store.import_netscape_text(".zhihu.com\tTRUE\t/\tTRUE\t2147483647\tz_c0\tZHIHU_TOK\n")

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/api/v4/me"):
            return httpx.Response(200, json={"url_token": "u1"})
        if "/people/u1/collections" in url:
            return httpx.Response(200, json={"data": [{"id": 100, "title": "我的收藏"}]})
        if "/collections/100/items" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "created": 1764028800,
                            "content": {
                                "id": "2109065330786149054",
                                "type": "pin",
                                "url": "https://www.zhihu.com/pin/2109065330786149054?native=0",
                                "author": {"name": "没完了是吧"},
                                "content": [
                                    {
                                        "type": "text",
                                        "content": (
                                            "<p>这篇新作把预训练 LLM 改造成 looped model，提升 37.7%。</p>"
                                            '<p>论文链接：<a href="https://link.zhihu.com/?target=https%3A//arxiv.org/abs/2601.00001">arXiv</a></p>'
                                        ),
                                    },
                                    {
                                        "type": "image",
                                        "original_url": "https://pica.zhimg.com/v2-abc123.png?source=e3d01f54",
                                        "url": "https://pic4.zhimg.com/100/v2-small.jpg",
                                    },
                                    {
                                        "type": "link",
                                        "title": "项目主页",
                                        "url": "https://link.zhihu.com/?target=https%3A//github.com/example/looped",
                                    },
                                ],
                            },
                        },
                        {
                            "created": 1764028900,
                            "content": {
                                "id": "1983871136161891665",
                                "type": "article",
                                "title": "命令行神器指南",
                                "url": "https://zhuanlan.zhihu.com/p/1983871136161891665",
                                "author": {"name": "GitHub Daily"},
                                "content": (
                                    '<p>第一段说明。</p>'
                                    '<figure>'
                                    '<noscript><img src="https://picx.zhimg.com/v2-dup.png"></noscript>'
                                    '<img src="data:image/svg+xml;utf8,<svg></svg>" data-original="https://picx.zhimg.com/v2-hero.png">'
                                    '<figcaption>主界面截图</figcaption>'
                                    '</figure>'
                                    '<pre><code class="language-bash">fzf --preview "cat {}"</code></pre>'
                                    '<p>地址：<a href="https://link.zhihu.com/?target=https%3A//github.com/junegunn/fzf">fzf</a></p>'
                                ),
                            },
                        },
                    ]
                },
            )
        if "zhimg.com/" in url:
            assert "zhihu.com" in req.headers.get("referer", "")
            return httpx.Response(200, headers={"content-type": "image/png"}, content=_TINY_PNG)
        return httpx.Response(404)

    plugin = ZhihuBookmarkPlugin(db, store, registry, logger, http_transport=httpx.MockTransport(handler))
    summary = await sync_bookmark_source(coord, db, plugin)
    assert summary["outcome"] == SyncOutcome.SUCCESS.value
    assert summary["ingested"] == 2

    with db.connect() as conn:
        docs = [dict(r) for r in conn.execute("SELECT * FROM documents ORDER BY created_at ASC").fetchall()]

    pin_doc = next(d for d in docs if "2109065330786149054" in d["canonical_url"])
    art_doc = next(d for d in docs if "1983871136161891665" in d["canonical_url"])

    # Source must be zhihu (not generic bookmark)
    assert pin_doc["source_type"] == "zhihu"
    assert art_doc["source_type"] == "zhihu"
    assert "?native=0" not in pin_doc["canonical_url"]

    # Pin title must come from actual text, NOT "Zhihu pin 2109065330786149054"
    assert not pin_doc["title"].startswith("Zhihu pin ")
    assert "looped model" in pin_doc["title"]

    pin_parsed = parse_markdown_file(tmp_path / "vault" / pin_doc["rel_path"])
    assert "[{'type':" not in pin_parsed.body
    assert "link.zhihu.com" not in pin_parsed.body
    assert "https://arxiv.org/abs/2601.00001" in pin_parsed.body
    assert "[项目主页](https://github.com/example/looped)" in pin_parsed.body
    assert f"../../assets/{pin_doc['id']}/img_01.png" in pin_parsed.body
    assert (tmp_path / "vault" / "raw" / "assets" / pin_doc["id"] / "img_01.png").read_bytes() == _TINY_PNG
    assert pin_parsed.frontmatter["attachments"] == [f"raw/assets/{pin_doc['id']}/img_01.png"]

    art_parsed = parse_markdown_file(tmp_path / "vault" / art_doc["rel_path"])
    assert "data:image/svg+xml" not in art_parsed.body
    assert "v2-dup.png" not in art_parsed.body
    assert "link.zhihu.com" not in art_parsed.body
    assert "[fzf](https://github.com/junegunn/fzf)" in art_parsed.body
    assert "```bash" in art_parsed.body
    assert f"![主界面截图](../../assets/{art_doc['id']}/img_01.png)" in art_parsed.body
    assert (tmp_path / "vault" / "raw" / "assets" / art_doc["id"] / "img_01.png").is_file()


def test_feed_and_document_resolve_legacy_bookmark_source_to_channel_and_serve_assets(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        c = app.state.container
        headers = {"Authorization": f"Bearer {c.session_token}"}
        # Simulate a legacy document saved with source_type="bookmark" and channel="zhihu"
        res = ingest_document(
            c.coord,
            title="Legacy Zhihu Bookmark",
            body="# Legacy\n\n![img](../../assets/doc_demo/img_01.png)\n",
            source_type="bookmark",
            channel="zhihu",
            origin_ref="https://zhuanlan.zhihu.com/p/999",
            canonical_url="https://zhuanlan.zhihu.com/p/999",
            collector_note="Zhihu collection: 我的收藏",
        )
        asset_file = cfg.vault_dir / "raw" / "assets" / "doc_demo" / "img_01.png"
        asset_file.parent.mkdir(parents=True, exist_ok=True)
        asset_file.write_bytes(_TINY_PNG)

        feed = client.get("/api/v1/feed/today", headers=headers).json()
        assert feed["items"][0]["source_type"] == "zhihu"
        assert feed["items"][0]["channel"] == "zhihu"
        assert feed["items"][0]["topic"] == "我的收藏"

        detail = client.get(f"/api/v1/documents/{res.doc_id}", headers=headers).json()
        assert detail["source_type"] == "zhihu"
        assert detail["channel"] == "zhihu"

        # Serve archived asset with query token (for <img> tags) and block traversal
        ok_asset = client.get(f"/api/v1/assets/doc_demo/img_01.png?token={c.session_token}")
        assert ok_asset.status_code == 200
        assert ok_asset.content == _TINY_PNG
        assert ok_asset.headers.get("x-content-type-options") == "nosniff"

        bad_unauth = client.get("/api/v1/assets/doc_demo/img_01.png")
        assert bad_unauth.status_code == 401

        bad_trav = client.get(f"/api/v1/assets/../../wiki/index.md?token={c.session_token}")
        assert bad_trav.status_code in {400, 403, 404}

        # init_schema() also idempotently backfills legacy 'bookmark' rows in SQLite
        c.db.init_schema()
        with c.db.connect() as conn:
            st = conn.execute("SELECT source_type FROM documents WHERE id = ?", (res.doc_id,)).fetchone()["source_type"]
        assert st == "zhihu"
