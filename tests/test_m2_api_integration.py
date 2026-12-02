from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.daemon.jobs import JobEventBus, JobRunner
from doraku.daemon.scheduler import DaemonScheduler
from doraku.ingest.plugins.base import FetchedContent, ItemRef, ListResult, SyncOutcome
from doraku.observability.logger import StructuredLogger
from doraku.storage.db import Database


def _make_cfg(tmp_path: Path) -> DorakuConfig:
    return DorakuConfig(
        vault_dir=tmp_path / "vault",
        runtime_dir=tmp_path / "rt",
        owner_names=["方汉"],
    )


def test_credentials_api_rejects_bad_platform_and_hides_values(tmp_path: Path):
    app = create_app(_make_cfg(tmp_path), enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        token = (tmp_path / "rt/state/session.token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}

        cookie_bytes = (
            "# Netscape HTTP Cookie File\n"
            ".zhihu.com\tTRUE\t/\tTRUE\t2147483647\tz_c0\tSUPER_SECRET_ZHIHU_VALUE\n"
            ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tSUPER_SECRET_X_AUTH\n"
            ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tSUPER_SECRET_X_CT0\n"
        ).encode("utf-8")

        up = client.post(
            "/api/v1/credentials/cookies/upload",
            headers=headers,
            files={"file": ("cookies.txt", cookie_bytes, "text/plain")},
        )
        assert up.status_code == 200
        body = up.json()
        assert body["imported"]["zhihu"] == 1
        assert body["imported"]["x"] == 2
        assert "SUPER_SECRET_ZHIHU_VALUE" not in up.text
        assert "SUPER_SECRET_X_AUTH" not in up.text

        st = client.get("/api/v1/credentials/status", headers=headers)
        assert st.status_code == 200
        assert st.json()["zhihu"]["has_auth"] is True
        assert st.json()["x"]["has_auth"] is True
        assert "SUPER_SECRET_ZHIHU_VALUE" not in st.text

        bad = client.delete("/api/v1/credentials/cookies/invalid_platform", headers=headers)
        assert bad.status_code == 400

        bad_form = client.post(
            "/api/v1/credentials/cookies/upload",
            headers=headers,
            files={"file": ("cookies.txt", cookie_bytes, "text/plain")},
            data={"platform": "../evil"},
        )
        assert bad_form.status_code == 400

        bad_trav = client.delete("/api/v1/credentials/cookies/..%2Fevil", headers=headers)
        assert bad_trav.status_code in {400, 404, 405}

        cleared = client.delete("/api/v1/credentials/cookies/zhihu", headers=headers)
        assert cleared.status_code == 200
        assert cleared.json()["cleared"] is True
        st2 = client.get("/api/v1/credentials/status", headers=headers).json()
        assert st2["zhihu"]["valid_count"] == 0


def test_plugin_enable_config_and_sync_source_dispatches_bookmark_plugin(tmp_path: Path):
    app = create_app(_make_cfg(tmp_path), enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        token = (tmp_path / "rt/state/session.token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}

        en = client.patch("/api/v1/plugins/hackernews", headers=headers, json={"enabled": True})
        assert en.status_code == 200
        assert en.json()["enabled"] is True

        cfg_resp = client.patch(
            "/api/v1/plugins/hackernews/config",
            headers=headers,
            json={"config": {"username": "pg"}},
        )
        assert cfg_resp.status_code == 200
        assert cfg_resp.json()["config"]["username"] == "pg"

        diag = client.post("/api/v1/plugins/hackernews/diagnose", headers=headers)
        assert diag.status_code == 200
        assert diag.json()["status"] == "ready"

        # Swap HN plugin transport to offline mock and trigger sync_source
        container = app.state.container
        hn_plugin = container.registry.get_source("hackernews")
        assert hn_plugin is not None

        async def stub_list(cursor: str | None) -> ListResult:
            return ListResult(
                outcome=SyncOutcome.SUCCESS,
                items=[
                    ItemRef(
                        external_id="hn:999",
                        title="HN Synced Story",
                        url="https://example.com/hn-999",
                        source_id="hackernews",
                        metadata={"collector_note": "HN fav"},
                    )
                ],
                next_cursor="hn:999",
            )

        async def stub_fetch(item: ItemRef) -> FetchedContent:
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body="# HN Synced Story\n\nSynced via M2 bookmark dispatcher.\n",
                canonical_url=item.url,
                author="pg",
            )

        hn_plugin.list_new_items = stub_list  # type: ignore[method-assign]
        hn_plugin.fetch_item_content = stub_fetch  # type: ignore[method-assign]

        sync = client.post("/api/v1/sources/hackernews/sync", headers=headers)
        assert sync.status_code == 200
        job_id = sync.json()["job_id"]
        asyncio.run(container.runner.run_until_idle())
        job = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
        assert job["status"] == "succeeded"
        assert job["result"]["plugin_id"] == "hackernews"
        assert job["result"]["ingested"] == 1


def test_active_search_plans_and_trigger_endpoints(tmp_path: Path):
    app = create_app(_make_cfg(tmp_path), enable_scheduler_loop=False, acquire_lock=False)
    with TestClient(app) as client:
        token = (tmp_path / "rt/state/session.token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}
        container = app.state.container
        container.coord.save_wiki_page(
            "wiki/me/focus.md",
            {"id": "me_focus", "title": "当前关注", "status": "confirmed"},
            "- Local-first LLM Wiki\n",
            validate_refs=False,
        )

        # Configure mock arXiv transport so endpoint runs 100% offline
        arxiv_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<entry><id>http://arxiv.org/abs/2612.11111v1</id><published>2026-12-01T00:00:00Z</published>"
            "<title>Local LLM Wiki Study</title><summary>Offline test paper.</summary>"
            "<author><name>Bob</name></author></entry></feed>"
        )
        container.active_search_plugin.http_transport = httpx.MockTransport(
            lambda req: httpx.Response(200, text=arxiv_xml)
        )

        plans_resp = client.get("/api/v1/search/plans?platforms=arxiv", headers=headers)
        assert plans_resp.status_code == 200
        plans = plans_resp.json()["plans"]
        assert len(plans) >= 1

        trig = client.post(
            "/api/v1/search/active",
            headers=headers,
            json={
                "platforms": ["arxiv"],
                "queries": [{"platform": "arxiv", "query": "local llm wiki", "intent": "explore"}],
                "rate_new": False,
            },
        )
        assert trig.status_code == 200
        job_id = trig.json()["job_id"]
        asyncio.run(container.runner.run_until_idle())
        job = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
        assert job["status"] == "succeeded"
        assert job["result"]["ingested"] == 1


def test_scheduler_seeds_daily_bookmarks_and_daily_search(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    runner = JobRunner(db, logger, JobEventBus())
    sched = DaemonScheduler(db, runner)
    sched.seed_default_schedules()
    with db.connect() as conn:
        names = {r["name"] for r in conn.execute("SELECT name FROM schedules").fetchall()}
    assert {"daily_rss", "daily_bookmarks", "daily_search", "daily_digest"}.issubset(names)
