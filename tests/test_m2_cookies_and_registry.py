from __future__ import annotations

import stat
from pathlib import Path

import pytest

from doraku.ingest.cookies import SUPPORTED_COOKIE_PLATFORMS, CookieStore
from doraku.ingest.plugins.base import SyncOutcome
from doraku.plugins.registry import PluginRegistry
from doraku.storage.db import Database


def test_cookie_store_permissions_redaction_and_status(tmp_path: Path):
    assert SyncOutcome.DEPENDENCY_MISSING.value == "dependency_missing"
    assert set(SUPPORTED_COOKIE_PLATFORMS) == {"zhihu", "x", "weibo", "youtube", "hackernews"}
    store = CookieStore(tmp_path / "state")
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".zhihu.com\tTRUE\t/\tTRUE\t2147483647\tz_c0\tSECRET_ZHIHU_TOKEN_123\n"
        ".zhihu.com\tTRUE\t/\tTRUE\t1000\told_tok\tEXPIRED_TOKEN\n"
        "#HttpOnly_.x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tSECRET_X_AUTH\n"
        ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\tSECRET_X_CT0\n"
    )
    imported = store.import_netscape_text(raw)
    assert imported["zhihu"] == 2
    assert imported["x"] == 2
    assert stat.S_IMODE((tmp_path / "state" / "cookies").stat().st_mode) == 0o700
    zh_file = store.export_netscape_for_platform("zhihu")
    assert zh_file is not None and stat.S_IMODE(zh_file.stat().st_mode) == 0o600
    status = store.platform_status("zhihu", now_ts=1_700_000_000)
    assert status["valid_count"] == 1 and status["expired_count"] == 1 and status["has_auth"] is True
    assert "SECRET_ZHIHU_TOKEN_123" not in str(status)
    assert "z_c0=SECRET_ZHIHU_TOKEN_123" in store.cookie_header_for("zhihu", now_ts=1_700_000_000)
    assert store.clear_platform("zhihu") is True
    assert store.platform_status("zhihu", now_ts=1_700_000_000)["valid_count"] == 0


def test_cookie_store_rejects_unknown_platform_and_registry_persists_config(tmp_path: Path):
    store = CookieStore(tmp_path / "state")
    with pytest.raises(ValueError):
        store.clear_platform("../evil")
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    reg = PluginRegistry(db)
    reg.register_widget("today_reading", "Today Reading", stage="M3")
    updated = reg.update_config("today_reading", {"max_items": 8})
    assert updated["config"] == {"max_items": 8}
    assert reg.get_config("today_reading") == {"max_items": 8}


def test_cookie_store_fallback_file_and_all_statuses(tmp_path: Path):
    fb = tmp_path / "chrome-cookies.txt"
    fb.write_text(
        "# Netscape HTTP Cookie File\n"
        ".weibo.com\tTRUE\t/\tTRUE\t2147483647\tSUB\tSECRET_WEIBO_SUB\n",
        encoding="utf-8",
    )
    store = CookieStore(tmp_path / "state", fallback_cookie_file=fb)
    statuses = store.all_statuses(now_ts=1_700_000_000)
    assert statuses["weibo"]["has_auth"] is True
    assert statuses["weibo"]["source"] == "fallback_file"
    assert "SECRET_WEIBO_SUB" not in str(statuses)
    exported = store.export_netscape_for_platform("weibo")
    assert exported is not None and exported.exists()
    assert stat.S_IMODE(exported.stat().st_mode) == 0o600
