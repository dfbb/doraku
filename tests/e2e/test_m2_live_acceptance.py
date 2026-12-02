from __future__ import annotations

import stat
from pathlib import Path

import httpx
import pytest

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.ingest.search import run_active_search
from doraku.llm.search_queries import SearchQueryPlan
from doraku.tui.app import DorakuTuiApp
from doraku.tui.client import DorakuHttpClient


@pytest.mark.live
async def test_m2_live_end_to_end_acceptance(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[2]
    cookie_path = repo_root / "test" / "chrome-cookies.txt"
    if not cookie_path.exists():
        pytest.skip("test/chrome-cookies.txt not present")

    cfg = DorakuConfig(
        vault_dir=tmp_path / "doraku M2 验收库" / "我的 知识库",
        runtime_dir=tmp_path / "doraku M2 运行态",
        owner_names=["方汉"],
    )
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)

    async with app.router.lifespan_context(app):
        container = app.state.container
        token = container.session_token
        transport = httpx.ASGITransport(app=app)

        # 1. Upload real test/chrome-cookies.txt via HTTP multipart endpoint
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            headers = {"Authorization": f"Bearer {token}"}
            raw_bytes = cookie_path.read_bytes()
            up = await http.post(
                "/api/v1/credentials/cookies/upload",
                headers=headers,
                files={"file": ("chrome-cookies.txt", raw_bytes, "text/plain")},
            )
            assert up.status_code == 200
            imported = up.json()["imported"]
            assert imported["zhihu"] > 0
            assert imported["x"] > 0
            assert imported["weibo"] > 0
            assert imported["youtube"] > 0

            # Verify 0600 permissions on stored cookie files
            for pid in ("zhihu", "x", "weibo", "youtube"):
                pf = cfg.state_dir / "cookies" / f"{pid}.txt"
                assert pf.exists()
                assert stat.S_IMODE(pf.stat().st_mode) == 0o600

            # 2. Diagnose all 5 bookmark platforms honestly
            diag_summary: dict[str, str] = {}
            for pid in ("zhihu", "x", "weibo", "youtube", "hackernews"):
                resp = await http.post(f"/api/v1/plugins/{pid}/diagnose", headers=headers)
                assert resp.status_code == 200
                body = resp.json()
                assert body["status"] in {"ready", "auth_required", "auth_expired", "dependency_missing"}
                diag_summary[pid] = body["status"]
            print("M2 platform diagnostics:", diag_summary)

        # 3. Run real active search: GitHub via local 3rd/runtime/venv/bin/agent-reach + live arXiv Atom API
        plans = [
            SearchQueryPlan(platform="github", query="yt-dlp", intent="explore", target_ref="focus:tools"),
            SearchQueryPlan(platform="arxiv", query="large language model agent", intent="explore", target_ref="focus:agents"),
        ]
        summary1 = await run_active_search(
            container.coord,
            None,
            container.active_search_plugin,
            custom_queries=plans,
            limit_per_query=2,
            rate_new=False,
        )
        print("M2 live active search summary:", summary1)
        assert summary1["platform_status"].get("github") == "success"
        assert summary1["platform_status"].get("arxiv") == "success"
        assert summary1["ingested"] >= 2

        # Repeat run deduplicates cleanly
        summary2 = await run_active_search(
            container.coord,
            None,
            container.active_search_plugin,
            custom_queries=plans,
            limit_per_query=2,
            rate_new=False,
        )
        assert summary2["deduplicated"] >= 2
        assert summary2["ingested"] == 0

        # 4. Drive Textual TUI against live daemon API
        tui_client = DorakuHttpClient("http://testserver", token=token, transport=transport)
        tui_app = DorakuTuiApp(tui_client)
        async with tui_app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            hits = await tui_app.run_search("yt-dlp")
            assert len(hits) >= 1
            logs = await tui_app.load_logs()
            assert len(logs) >= 1
        await tui_client.aclose()

        # 5. Confirm zero real cookie values leaked to JSONL logs
        sample_secrets = [
            e.value
            for pid in ("zhihu", "x", "weibo", "youtube")
            for e in container.cookie_store.get_platform_cookies(pid)
            if len(e.value) >= 16
        ][:20]
        log_blob = "\n".join(p.read_text(encoding="utf-8") for p in cfg.logs_dir.glob("*.jsonl"))
        for secret in sample_secrets:
            assert secret not in log_blob
