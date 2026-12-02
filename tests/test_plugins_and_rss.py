from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from doraku.ingest.plugins.base import (
    AgentReachAdapter,
    HealthReport,
    SyncOutcome,
)
from doraku.ingest.plugins.m2_placeholders import (
    create_m2_placeholder_plugins,
    parse_netscape_cookies,
)
from doraku.ingest.plugins.rss import RssSourcePlugin, import_opml, parse_opml
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.db import Database


def test_opml_import_dedups_feeds_and_preserves_groups(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    opml = """<?xml version="1.0"?><opml version="2.0"><body>
      <outline text="A" xmlUrl="https://ex.com/feed?utm_source=1"/>
      <outline text="A dup" xmlUrl="https://ex.com/feed"/>
      <outline text="Podcasts"><outline text="小宇宙" xmlUrl="https://rsshub.bestblogs.dev/xiaoyuzhou/podcast/1"/></outline>
    </body></opml>"""
    parsed = parse_opml(opml)
    assert len(parsed) == 3
    assert parsed[2].group == "Podcasts"

    res = import_opml(db, opml)
    assert res["added"] == 2 and res["deduplicated"] == 1


@pytest.mark.asyncio
async def test_rss_handles_podcast_without_audio_download_and_isolates_failures(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    import_opml(
        db,
        """<?xml version="1.0"?><opml version="2.0"><body>
      <outline text="Pod" xmlUrl="https://rsshub.bestblogs.dev/xiaoyuzhou/podcast/1"/>
      <outline text="Broken" xmlUrl="https://broken.example.com/feed"/>
    </body></opml>""",
    )
    requested_urls: list[str] = []
    podcast_xml = """<rss><channel><item><title>Ep1</title><link>https://pod.ex/1</link>
      <description>Show notes text explaining key model benchmark trends.</description>
      <enclosure url="https://cdn.ex/huge.mp3" type="audio/mpeg" length="99999999"/>
    </item></channel></rss>"""

    def handler(req: httpx.Request) -> httpx.Response:
        requested_urls.append(str(req.url))
        if "broken.example.com" in str(req.url):
            return httpx.Response(503)
        return httpx.Response(200, text=podcast_xml)

    plugin = RssSourcePlugin(
        db,
        StructuredLogger(tmp_path / "logs", mirror_stdout=False),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = await plugin.list_new_items(cursor=None)
    assert result.outcome == SyncOutcome.PARTIAL_SUCCESS
    assert len(result.items) == 1
    assert result.items[0].metadata["audio_url"] == "https://cdn.ex/huge.mp3"
    assert not any(u.endswith(".mp3") for u in requested_urls)
    assert len(result.errors) == 1

    fetched = await plugin.fetch_item_content(result.items[0])
    assert fetched.outcome == SyncOutcome.SUCCESS
    assert "Show notes text" in fetched.body
    assert not any(u.endswith(".mp3") for u in requested_urls)


def test_agent_reach_rejects_symlink_home(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    adapter = AgentReachAdapter(
        runtime_dir=link,
        logger=StructuredLogger(tmp_path / "logs", mirror_stdout=False),
    )
    with pytest.raises(RuntimeError, match="symlink"):
        adapter.validate_runtime_home()


@pytest.mark.asyncio
async def test_m2_placeholders_report_planned_and_parse_cookie_file_and_registry(tmp_path: Path):
    cookie_file = tmp_path / "chrome-cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n.zhihu.com\tTRUE\t/\tTRUE\t1999999999\tz_c0\tdummy\n",
        encoding="utf-8",
    )
    cookies = parse_netscape_cookies(cookie_file)
    assert len(cookies) == 1 and cookies[0]["domain"] == ".zhihu.com"

    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    registry = PluginRegistry(db)
    for plugin in create_m2_placeholder_plugins(cookie_file=cookie_file):
        registry.register_source(plugin)

    listed = registry.list_plugins()
    ids = {p["plugin_id"] for p in listed}
    assert {"zhihu", "x", "weibo", "youtube", "hackernews"}.issubset(ids)

    report = await registry.diagnose("zhihu")
    assert isinstance(report, HealthReport)
    assert report.status == "planned_m2"
    assert report.details["cookie_present"] is True
