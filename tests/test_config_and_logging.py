from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from doraku.config import (
    DorakuConfig,
    ModelEndpointConfig,
    load_config,
    resolve_secret,
    save_config,
)
from doraku.observability.logger import StructuredLogger, redact_payload


def test_config_defaults_and_secret_resolution(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_TOKEN", "sk-secret-deepseek-12345")
    monkeypatch.delenv("DORAKU_HOST", raising=False)
    monkeypatch.delenv("DORAKU_PORT", raising=False)
    monkeypatch.delenv("DORAKU_VAULT_DIR", raising=False)
    rt = tmp_path / "rt"
    cfg = load_config(runtime_dir=rt)

    assert isinstance(cfg, DorakuConfig)
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 7788
    assert cfg.batch_model.llm_model == "deepseek-flash"
    assert cfg.batch_model.llm_base_url == "https://api.deepseek.com/"
    assert cfg.batch_model.llm_type == "openai_completion"
    assert cfg.strong_default_model == "claude-sonnet-5-5"
    assert "claude-opus-5-5" in cfg.strong_models
    assert "gpt-6.2-astra" in cfg.strong_models
    assert resolve_secret("DEEPSEEK_TOKEN", rt) == "sk-secret-deepseek-12345"

    # Runtime dir must enforce 0700 permissions
    mode = stat.S_IMODE(rt.stat().st_mode)
    assert mode == 0o700


def test_config_save_reload_and_secrets_file_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CLAUDE_TOKEN", raising=False)
    rt = tmp_path / "rt"
    cfg = load_config(runtime_dir=rt)
    cfg.port = 8899
    cfg.owner_names = ["方汉", "Han"]
    save_config(cfg)

    reloaded = load_config(runtime_dir=rt)
    assert reloaded.port == 8899
    assert reloaded.owner_names == ["方汉", "Han"]

    secrets_file = rt / "secrets.env"
    secrets_file.write_text('CLAUDE_TOKEN="sk-ant-from-file"\n# comment\nEMPTY=\n', encoding="utf-8")
    os.chmod(secrets_file, 0o600)
    assert resolve_secret("CLAUDE_TOKEN", rt) == "sk-ant-from-file"
    assert resolve_secret("MISSING_KEY", rt) is None


def test_logger_redacts_secrets_and_filters_by_job_id(tmp_path: Path):
    logger = StructuredLogger(tmp_path / "logs", max_bytes=4096)
    logger.log(
        "INFO",
        "ingest.rss",
        "sync started Bearer sk-inline-999999",
        job_id="job_1",
        plugin_id="rss",
        detail={
            "Authorization": "Bearer sk-abc",
            "cookie": "sid=xyz",
            "nested": {"api_key": "secret-val", "raw_body": "TOP SECRET PRIVATE TEXT"},
            "chat_text": "private chat line",
            "body_preview": "private",
            "ok_count": 3,
        },
    )
    logger.log("DEBUG", "ingest.rss", "hidden debug", job_id="job_1")
    logger.set_debug_modules({"ingest.rss"})
    logger.log("DEBUG", "ingest.rss", "visible debug", job_id="job_1")
    logger.log("ERROR", "llm.router", "timeout", job_id="job_2", error_kind="timeout")

    rows = logger.query(job_id="job_1")
    assert len(rows) == 2
    assert rows[0]["detail"]["Authorization"] == "[REDACTED]"
    assert rows[0]["detail"]["cookie"] == "[REDACTED]"
    assert rows[0]["detail"]["nested"]["api_key"] == "[REDACTED]"
    assert "raw_body" not in rows[0]["detail"]["nested"]
    assert "chat_text" not in rows[0]["detail"]
    assert rows[0]["detail"]["ok_count"] == 3
    assert "sk-inline-999999" not in rows[0]["msg"]

    raw_text = next((tmp_path / "logs").glob("*.jsonl")).read_text(encoding="utf-8")
    assert "sk-abc" not in raw_text
    assert "sid=xyz" not in raw_text
    assert "TOP SECRET PRIVATE TEXT" not in raw_text
    assert "private chat line" not in raw_text

    err_rows = logger.query(level="ERROR", module="llm.router")
    assert len(err_rows) == 1
    assert err_rows[0]["error_kind"] == "timeout"


def test_logger_rotates_and_cleans_old_logs(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    stale_day = (datetime.now(timezone.utc) - timedelta(days=20)).strftime("%Y-%m-%d")
    stale_file = log_dir / f"doraku-{stale_day}.jsonl"
    stale_file.write_text(json.dumps({"msg": "old"}) + "\n", encoding="utf-8")

    logger = StructuredLogger(log_dir, retention_days=14, max_bytes=300)
    for i in range(6):
        logger.log("INFO", "daemon", f"event-{i}-" + "x" * 80, job_id="job_rot")

    assert not stale_file.exists()
    rotated = list(log_dir.glob("doraku-*.jsonl*"))
    assert len(rotated) >= 2
    assert redact_payload({"token": "abc", "safe": "ok"}) == {"token": "[REDACTED]", "safe": "ok"}


def test_logger_preserves_usage_token_counts_while_redacting_secret_tokens():
    cleaned = redact_payload(
        {
            "auth_token": "sk-secret",
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 450,
                "total_tokens": 1650,
                "prompt_cache_hit_tokens": 800,
            },
        }
    )
    assert cleaned["auth_token"] == "[REDACTED]"
    assert cleaned["usage"]["prompt_tokens"] == 1200
    assert cleaned["usage"]["total_tokens"] == 1650
