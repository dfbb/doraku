from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.ingest.agent_reach_login import AgentReachLoginService
from doraku.ingest.cookies import PLATFORM_DOMAINS, CookieStore
from doraku.observability.logger import StructuredLogger


def _read_all_logs(logs_dir: Path) -> str:
    if not logs_dir.exists():
        return ""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(logs_dir.glob("*.jsonl")))


@pytest.mark.asyncio
async def test_login_precheck_reports_display_unavailable_and_setup_required_without_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ar_home = tmp_path / "ar-home"
    ar_home.mkdir()
    store = CookieStore(tmp_path / "state")
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    launched_urls: list[str] = []

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    svc_no_display = AgentReachLoginService(
        ar_home,
        store,
        logger,
        chrome_checker=lambda: "/usr/bin/chromium",
        browser_starter=lambda url: launched_urls.append(url),
    )
    res1 = await svc_no_display.start_login("x")
    assert res1["ok"] is False
    assert res1["status"] == "display_unavailable"
    assert res1["display_available"] is False
    assert launched_urls == []

    monkeypatch.setenv("DISPLAY", ":0")
    svc_no_chrome = AgentReachLoginService(
        ar_home,
        store,
        logger,
        chrome_checker=lambda: None,
        browser_starter=lambda url: launched_urls.append(url),
    )
    res2 = await svc_no_chrome.start_login("x")
    assert res2["ok"] is False
    assert res2["status"] == "setup_required"
    assert res2["display_available"] is True
    assert res2["chrome_found"] is False
    assert res2["hint"]
    assert launched_urls == []

    svc_ready = AgentReachLoginService(
        ar_home,
        store,
        logger,
        chrome_checker=lambda: "/usr/bin/chromium",
        browser_starter=lambda url: launched_urls.append(url),
    )
    res3 = await svc_ready.start_login("x")
    assert res3["ok"] is True
    assert res3["status"] == "launching"
    assert res3["opened_url"] == "https://x.com/i/flow/login"
    await svc_ready.wait_pending()
    assert launched_urls == ["https://x.com/i/flow/login"]


@pytest.mark.asyncio
async def test_sync_cookies_uses_cdp_then_falls_back_to_session_json_without_secret_leak(
    tmp_path: Path,
) -> None:
    assert "zhihu" in PLATFORM_DOMAINS
    ar_home = tmp_path / "ar-home"
    ar_home.mkdir()
    logs_dir = tmp_path / "logs"
    store = CookieStore(tmp_path / "state")
    logger = StructuredLogger(logs_dir, mirror_stdout=False)

    # Case 1: live CDP returns zhihu valid cookie + expired cookie + unrelated domain cookie
    cdp_payload = [
        {
            "name": "z_c0",
            "value": "SECRET_ZHIHU_1",
            "domain": ".zhihu.com",
            "path": "/",
            "expires": 2147483647,
            "httpOnly": True,
            "secure": True,
        },
        {
            "name": "old_zh",
            "value": "EXPIRED_ZHIHU",
            "domain": ".zhihu.com",
            "path": "/",
            "expires": 1000,
            "httpOnly": False,
            "secure": True,
        },
        {
            "name": "other",
            "value": "UNRELATED_COOKIE",
            "domain": ".example.com",
            "path": "/",
            "expires": 2147483647,
            "httpOnly": False,
            "secure": False,
        },
    ]
    svc_cdp = AgentReachLoginService(
        ar_home,
        store,
        logger,
        cdp_cookie_fetcher=lambda: cdp_payload,
    )
    res_zhihu = await svc_cdp.sync_cookies("zhihu")
    assert res_zhihu["ok"] is True
    assert res_zhihu["source"] == "cdp"
    assert res_zhihu["imported_count"] == 1
    zh_status = store.platform_status("zhihu")
    assert zh_status["has_auth"] is True
    assert zh_status["valid_count"] == 1
    zh_file = store.export_netscape_for_platform("zhihu")
    assert zh_file is not None and stat.S_IMODE(zh_file.stat().st_mode) == 0o600
    assert "SECRET_ZHIHU_1" not in json.dumps(res_zhihu)

    # Case 2: browser closed (CDP returns None) -> fallback to session.json
    session_file = ar_home / ".agent-reach" / "browser" / "session.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(
        json.dumps(
            {
                "cookies": [
                    {
                        "name": "SUB",
                        "value": "SECRET_WEIBO_2",
                        "domain": ".weibo.com",
                        "path": "/",
                        "expires": 2147483647,
                        "httpOnly": True,
                        "secure": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    os.chmod(session_file, 0o600)

    svc_fallback = AgentReachLoginService(
        ar_home,
        store,
        logger,
        cdp_cookie_fetcher=lambda: None,
    )
    res_weibo = await svc_fallback.sync_cookies("weibo")
    assert res_weibo["ok"] is True
    assert res_weibo["source"] == "session_json"
    assert res_weibo["imported_count"] == 1
    wb_status = store.platform_status("weibo")
    assert wb_status["has_auth"] is True
    assert "SECRET_WEIBO_2" not in json.dumps(res_weibo)

    log_text = _read_all_logs(logs_dir)
    assert "SECRET_ZHIHU_1" not in log_text
    assert "SECRET_WEIBO_2" not in log_text


@pytest.mark.asyncio
async def test_sync_cookies_rejects_symlink_outside_home_and_oversized_session_json(
    tmp_path: Path,
) -> None:
    ar_home = tmp_path / "ar-home"
    browser_dir = ar_home / ".agent-reach" / "browser"
    browser_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps({"cookies": [{"name": "z_c0", "value": "LEAK", "domain": ".zhihu.com"}]}),
        encoding="utf-8",
    )
    session_link = browser_dir / "session.json"
    session_link.symlink_to(outside)

    store = CookieStore(tmp_path / "state")
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    svc = AgentReachLoginService(ar_home, store, logger, cdp_cookie_fetcher=lambda: None)

    with pytest.raises(ValueError):
        await svc.sync_cookies("zhihu")
    assert store.platform_status("zhihu")["has_auth"] is False

    # Replace symlink with oversized (>4MB) file
    session_link.unlink()
    session_link.write_bytes(b"{" + b" " * (4 * 1024 * 1024 + 64) + b"}")
    with pytest.raises(ValueError):
        await svc.sync_cookies("zhihu")


def test_agent_reach_login_and_sync_api_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    cfg = DorakuConfig(
        vault_dir=tmp_path / "vault",
        runtime_dir=tmp_path / "rt",
        agent_reach_home=tmp_path / "ar-home",
    )
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    launched: list[str] = []

    with TestClient(app) as client:
        token = (tmp_path / "rt/state/session.token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}

        svc = app.state.container.agent_reach_login
        svc._chrome_checker = lambda: "/usr/bin/chromium"
        svc._browser_starter = lambda url: launched.append(url)
        svc._cdp_cookie_fetcher = lambda: [
            {
                "name": "z_c0",
                "value": "API_SECRET_ZHIHU",
                "domain": ".zhihu.com",
                "path": "/",
                "expires": 2147483647,
                "httpOnly": True,
                "secure": True,
            }
        ]

        login_resp = client.post("/api/v1/credentials/agent-reach/zhihu/login", headers=headers)
        assert login_resp.status_code == 200
        login_data = login_resp.json()
        assert login_data["ok"] is True
        assert login_data["status"] == "launching"
        assert login_data["opened_url"] == "https://www.zhihu.com/signin"

        sync_resp = client.post("/api/v1/credentials/agent-reach/zhihu/sync", headers=headers)
        assert sync_resp.status_code == 200
        sync_data = sync_resp.json()
        assert sync_data["ok"] is True
        assert sync_data["imported_count"] == 1
        assert sync_data["cookie_status"]["has_auth"] is True
        assert sync_data["plugin_status"]["status"] == "ready"
        assert "API_SECRET_ZHIHU" not in sync_resp.text

        # Unknown platform -> 400
        bad_login = client.post("/api/v1/credentials/agent-reach/unknown_plat/login", headers=headers)
        assert bad_login.status_code == 400
        bad_sync = client.post("/api/v1/credentials/agent-reach/unknown_plat/sync", headers=headers)
        assert bad_sync.status_code == 400

    assert launched == ["https://www.zhihu.com/signin"]
    log_text = _read_all_logs(tmp_path / "rt/logs")
    assert "API_SECRET_ZHIHU" not in log_text


def test_import_cdp_cookies_handles_session_cookies_and_rejects_malformed(tmp_path: Path) -> None:
    store = CookieStore(tmp_path / "state")
    count = store.import_cdp_cookies(
        "x",
        [
            {
                "name": "auth_token",
                "value": "SESSION_X_TOKEN",
                "domain": ".x.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
            },
            {
                "name": "ct0",
                "value": "SESSION_X_CT0",
                "domain": "x.com",
                "path": "/",
                "session": True,
                "httpOnly": False,
                "secure": True,
            },
            {
                "name": "bad\tname",
                "value": "BAD",
                "domain": ".x.com",
                "expires": 2147483647,
            },
        ],
    )
    assert count == 2
    st = store.platform_status("x")
    assert st["has_auth"] is True
    assert st["valid_count"] == 2
    with pytest.raises(ValueError):
        store.import_cdp_cookies("invalid_platform", [])


def test_default_chrome_binary_subproc_precheck_is_fast_and_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    svc = AgentReachLoginService(
        tmp_path / "ar-home",
        CookieStore(tmp_path / "state"),
        StructuredLogger(tmp_path / "logs", mirror_stdout=False),
    )
    ready = svc.check_browser_ready()
    assert ready["display_available"] is True
    assert ready["status"] in {"ready", "setup_required"}


def test_agent_reach_repo_override_and_find_spec_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    # 1. DORAKU_AGENT_REACH_REPO env var override is honored and prepended to PYTHONPATH when it exists
    custom_repo = tmp_path / "custom-ar-repo"
    pkg_dir = custom_repo / "agent_reach" / "runtime"
    pkg_dir.mkdir(parents=True)
    (custom_repo / "agent_reach" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "browser.py").write_text(
        "def chrome_binary():\n    return '/opt/custom/chromium'\n"
        "def start(url):\n    pass\n",
        encoding="utf-8",
    )
    (pkg_dir / "cdp.py").write_text(
        "def call(method):\n    return {'cookies': [{'name': 'k', 'value': 'v', 'domain': '.x.com'}]}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("DORAKU_AGENT_REACH_REPO", str(custom_repo))
    svc_override = AgentReachLoginService(
        tmp_path / "ar-home-1",
        CookieStore(tmp_path / "state-1"),
        StructuredLogger(tmp_path / "logs-1", mirror_stdout=False),
    )
    assert svc_override.agent_reach_repo == custom_repo
    env_override = svc_override._subprocess_env()
    assert env_override["PYTHONPATH"].split(os.pathsep)[0] == str(custom_repo)
    assert svc_override._default_chrome_binary() == "/opt/custom/chromium"
    assert svc_override._default_cdp_get_cookies() == [{"name": "k", "value": "v", "domain": ".x.com"}]

    # 2. Missing repo on disk falls back cleanly to find_spec('agent_reach') without prepending missing dir
    missing_repo = tmp_path / "nonexistent-ar-repo"
    monkeypatch.setenv("PYTHONPATH", str(custom_repo))
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: object() if name == "agent_reach" else None,
    )
    svc_fallback = AgentReachLoginService(
        tmp_path / "ar-home-2",
        CookieStore(tmp_path / "state-2"),
        StructuredLogger(tmp_path / "logs-2", mirror_stdout=False),
        agent_reach_repo=missing_repo,
    )
    env_fallback = svc_fallback._subprocess_env()
    assert str(missing_repo) not in env_fallback.get("PYTHONPATH", "")
    assert svc_fallback._default_chrome_binary() == "/opt/custom/chromium"
    assert svc_fallback._default_cdp_get_cookies() == [{"name": "k", "value": "v", "domain": ".x.com"}]

    # 3. When both repo is missing AND find_spec returns None, report unavailable cleanly
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert svc_fallback._default_chrome_binary() is None
    assert svc_fallback._default_cdp_get_cookies() is None
    with pytest.raises(RuntimeError, match="Agent-Reach"):
        svc_fallback._default_browser_start("https://x.com/i/flow/login")
