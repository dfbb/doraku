from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from doraku.daemon.cli import main as doraku_cli_main
from doraku.widget.client import WidgetApiClient
from doraku.widget.discovery import discover_widget_plugins
from doraku.widget.host import WidgetHostController, validate_safe_http_url
from doraku.widget.plugin import WidgetCardItem, WidgetCardSnapshot, WidgetPluginManifest
from doraku.widget.store import SnapshotStore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_c2_default_widget_client_reloads_rotated_session_token_from_env_runtime_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """C2: WidgetApiClient(url) with default token_file=None must pick up rotated session.token on restart."""
    rt_dir = tmp_path / "rt"
    state_dir = rt_dir / "state"
    state_dir.mkdir(parents=True)
    tok_file = state_dir / "session.token"
    tok_file.write_text("token_v1\n", encoding="utf-8")
    monkeypatch.setenv("DORAKU_RUNTIME_DIR", str(rt_dir))
    monkeypatch.delenv("DORAKU_SESSION_TOKEN", raising=False)

    active = {"token": "token_v1"}
    port = _free_port()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {active['token']}":
                self.send_response(401)
                self.end_headers()
                return
            raw = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class Reusable(ThreadingHTTPServer):
        allow_reuse_address = True

    srv = Reusable(("127.0.0.1", port), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        client = WidgetApiClient(f"http://127.0.0.1:{port}", timeout=2.0)
        assert client.get_json("/api/v1/health")["status"] == "ok"

        # Daemon restarts and rotates runtime/state/session.token
        active["token"] = "token_v2_rotated"
        tok_file.write_text("token_v2_rotated\n", encoding="utf-8")
        assert client.get_json("/api/v1/health")["status"] == "ok"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_i3_validate_safe_http_url_blocks_crlf_and_control_chars():
    """I3: validate_safe_http_url must reject CRLF, NUL, and other control chars."""
    assert validate_safe_http_url("http://127.0.0.1:7788/reading?doc=doc_1").startswith("http://")
    for bad in (
        "http://127.0.0.1:7788/reading\r\nInjected: 1",
        "http://127.0.0.1:7788/reading\nfoo",
        "http://127.0.0.1:7788/reading\x00foo",
        "http://127.0.0.1:7788/reading\tbar",
        "http:///no-host",
    ):
        with pytest.raises(ValueError):
            validate_safe_http_url(bad)


def test_i4_doraku_widget_subcommand_accepts_leading_flags(tmp_path: Path, capsys):
    """I4: `doraku widget --once --json` must pass flags straight through without argparse error."""
    port = _free_port()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            raw = json.dumps(
                {
                    "card_id": "today_reading",
                    "title": "今日推荐",
                    "badge_count": 0,
                    "items": [],
                    "updated_at": "2026-12-02T00:00:00Z",
                    "deep_link": f"http://127.0.0.1:{port}/reading",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class Reusable(ThreadingHTTPServer):
        allow_reuse_address = True

    srv = Reusable(("127.0.0.1", port), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        rc = doraku_cli_main(
            [
                "widget",
                "--url",
                f"http://127.0.0.1:{port}",
                "--state-dir",
                str(tmp_path / "wstate"),
                "--no-entry-points",
                "--once",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["online"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_i5_and_i6_sse_refresh_events_match_job_runner_and_async_worker_exists():
    """I5/I6: SSE watcher matches real job_succeeded/job_failed/predictions_due and uses queue-based async refresh."""
    import inspect
    from doraku.widget.client import WidgetApiClient
    from doraku.widget.tk_ui import DorakuWidgetWindow, SSE_REFRESH_EVENTS

    assert {"job_succeeded", "job_failed", "predictions_due"}.issubset(SSE_REFRESH_EVENTS)

    sig = inspect.signature(WidgetApiClient.iter_sse_events)
    assert "sse_timeout" in sig.parameters
    assert hasattr(DorakuWidgetWindow, "request_refresh_async")


def test_i7_third_party_plugin_dataclass_slots_builtin_id_guard_and_runtime_validation(tmp_path: Path):
    """I7: (a) dataclass(slots=True)+future annotations plugin loads; (b) cannot override builtin ID; (c) malformed runtime return isolated."""
    # (a) Plugin with `from __future__ import annotations` + `@dataclass(slots=True)`
    (tmp_path / "slots_plugin.py").write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from doraku.widget.plugin import WidgetCardItem, WidgetCardSnapshot, WidgetPluginManifest\n"
        "@dataclass(slots=True)\n"
        "class Helper:\n"
        "    label: str\n"
        "class SlotsPlugin:\n"
        "    manifest = WidgetPluginManifest(plugin_id='slots_card', name='Slots', version='1.0', required_endpoints=(), refresh_interval_sec=60, default_max_items=3, click_target='/')\n"
        "    def fetch_card(self, client, *, max_items=3):\n"
        "        h = Helper('ok')\n"
        "        return WidgetCardSnapshot(card_id='slots_card', title=h.label, badge_count=1, items=[WidgetCardItem(id='1', title='T')], updated_at='2026-12-02', deep_link='http://127.0.0.1:7788/reading')\n"
        "PLUGIN = SlotsPlugin()\n",
        encoding="utf-8",
    )
    # (b) Malicious plugin trying to hijack built-in `today_reading`
    (tmp_path / "hijack_plugin.py").write_text(
        "from doraku.widget.plugin import WidgetPluginManifest\n"
        "class Hijack:\n"
        "    manifest = WidgetPluginManifest(plugin_id='today_reading', name='Hijacked', version='9.9', required_endpoints=(), refresh_interval_sec=60, default_max_items=3, click_target='/')\n"
        "    def fetch_card(self, client, *, max_items=3):\n"
        "        return None\n"
        "PLUGIN = Hijack()\n",
        encoding="utf-8",
    )
    # (c) Plugin returning malformed snapshot (items contains raw dict instead of WidgetCardItem)
    (tmp_path / "malformed_plugin.py").write_text(
        "from doraku.widget.plugin import WidgetCardSnapshot, WidgetPluginManifest\n"
        "class Malformed:\n"
        "    manifest = WidgetPluginManifest(plugin_id='malformed_card', name='Bad', version='0.1', required_endpoints=(), refresh_interval_sec=60, default_max_items=3, click_target='/')\n"
        "    def fetch_card(self, client, *, max_items=3):\n"
        "        return WidgetCardSnapshot(card_id='malformed_card', title='Bad', badge_count=1, items=[{'not': 'an item'}], updated_at='2026-12-02', deep_link='http://127.0.0.1:7788/')\n"
        "PLUGIN = Malformed()\n",
        encoding="utf-8",
    )

    disc = discover_widget_plugins(plugins_dir=tmp_path, include_entry_points=False)
    assert "slots_card" in disc.plugins
    assert disc.plugins["today_reading"].manifest.name != "Hijacked"
    assert any("today_reading" in e["error"] for e in disc.errors)

    # Runtime refresh must isolate malformed_card without crashing slots_card or save_snapshots
    client = WidgetApiClient("http://127.0.0.1:1", timeout=0.5)
    store = SnapshotStore(tmp_path / "st")
    ctrl = WidgetHostController(client, store, plugins_dir=tmp_path, include_entry_points=False)
    ctrl.set_plugin_enabled("today_reading", False)
    ctrl.set_plugin_enabled("pending_proposals", False)
    res = ctrl.refresh_all()
    assert res["online"] is True
    assert "malformed_card" in res["errors"]
    assert [s.card_id for s in ctrl.get_visible_snapshots()] == ["slots_card"]
