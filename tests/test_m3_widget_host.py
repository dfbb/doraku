from __future__ import annotations

import json
import socket
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from doraku.widget.client import WidgetApiClient, resolve_widget_token
from doraku.widget.host import WidgetHostController
from doraku.widget.store import SnapshotStore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_mock_server(port: int, state: dict[str, Any]) -> tuple[ThreadingHTTPServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {state['token']}":
                self.send_response(401)
                self.end_headers()
                return
            if self.path.startswith("/api/v1/health"):
                body = {"status": "ok"}
            elif self.path.startswith("/api/v1/widgets/cards/today_reading"):
                body = {
                    "card_id": "today_reading",
                    "title": "今日推荐阅读",
                    "badge_count": len(state["reading_items"]),
                    "updated_at": state["updated_at"],
                    "deep_link": f"http://127.0.0.1:{port}/reading",
                    "items": state["reading_items"],
                }
            elif self.path.startswith("/api/v1/widgets/cards/pending_proposals"):
                body = {
                    "card_id": "pending_proposals",
                    "title": "待审观点提案",
                    "badge_count": 1,
                    "updated_at": state["updated_at"],
                    "deep_link": f"http://127.0.0.1:{port}/wiki?tab=proposals",
                    "items": [
                        {
                            "id": "prop_1",
                            "title": "观点提案 1",
                            "subtitle": "建议新表述",
                            "deep_link": f"http://127.0.0.1:{port}/wiki?proposal=prop_1",
                        }
                    ],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True

    srv = ReusableServer(("127.0.0.1", port), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th


def test_widget_host_offline_snapshot_and_auto_reconnect(tmp_path: Path):
    port = _free_port()
    token_file = tmp_path / "session.token"
    token_file.write_text("tok_widget_123\n", encoding="utf-8")
    assert resolve_widget_token(None, token_file) == "tok_widget_123"

    state: dict[str, Any] = {
        "token": "tok_widget_123",
        "updated_at": "2026-12-02T08:00:00Z",
        "reading_items": [
            {"id": "doc_1", "title": "First Article", "subtitle": "Why read 1", "score": 5, "deep_link": f"http://127.0.0.1:{port}/reading?doc=doc_1"},
            {"id": "doc_2", "title": "Second Article", "subtitle": "Why read 2", "score": 4, "deep_link": f"http://127.0.0.1:{port}/reading?doc=doc_2"},
            {"id": "doc_3", "title": "Third Article", "subtitle": "Why read 3", "score": 4, "deep_link": f"http://127.0.0.1:{port}/reading?doc=doc_3"},
        ],
    }
    srv, th = _start_mock_server(port, state)
    store = SnapshotStore(tmp_path / "widget-state")
    client = WidgetApiClient(f"http://127.0.0.1:{port}", token="tok_widget_123", timeout=2.0)
    ctrl = WidgetHostController(client, store, include_entry_points=False)

    try:
        r1 = ctrl.refresh_all()
        assert r1["online"] is True
        first_sync = r1["last_synced_at"]
        assert first_sync
        snaps1 = ctrl.get_visible_snapshots()
        assert len(snaps1) == 2
        assert snaps1[0].stale is False
        assert snaps1[0].items[0].title == "First Article"
        assert stat.S_IMODE((tmp_path / "widget-state").stat().st_mode) == 0o700
        assert stat.S_IMODE((tmp_path / "widget-state" / "snapshots.json").stat().st_mode) == 0o600
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)

    # Backend offline: cached snapshot preserved with stale=True and original last_synced_at
    r_off = ctrl.refresh_all()
    assert r_off["online"] is False
    assert r_off["last_synced_at"] == first_sync
    snaps_off = ctrl.get_visible_snapshots()
    assert len(snaps_off) == 2
    assert snaps_off[0].stale is True
    assert snaps_off[0].items[0].title == "First Article"

    # Fresh controller instance reading cold cache while backend still offline
    ctrl2 = WidgetHostController(client, SnapshotStore(tmp_path / "widget-state"), include_entry_points=False)
    snaps_cold = ctrl2.get_visible_snapshots()
    assert snaps_cold[0].items[0].title == "First Article"
    assert ctrl2.last_synced_at == first_sync

    # Backend comes back online with new article -> auto-recovers
    state["updated_at"] = "2026-12-02T09:00:00Z"
    state["reading_items"] = [
        {"id": "doc_9", "title": "Fresh Reconnected Article", "subtitle": "New insight", "score": 5, "deep_link": f"http://127.0.0.1:{port}/reading?doc=doc_9"}
    ]
    srv2, th2 = _start_mock_server(port, state)
    try:
        r_back = ctrl.refresh_all()
        assert r_back["online"] is True
        snaps_back = ctrl.get_visible_snapshots()
        assert snaps_back[0].stale is False
        assert snaps_back[0].items[0].title == "Fresh Reconnected Article"
    finally:
        srv2.shutdown()
        srv2.server_close()
        th2.join(timeout=2.0)


def test_widget_host_enable_disable_and_max_items_persistence(tmp_path: Path):
    port = _free_port()
    state = {
        "token": "tok_p",
        "updated_at": "2026-12-02T08:00:00Z",
        "reading_items": [
            {"id": f"doc_{i}", "title": f"Art {i}", "subtitle": f"Sub {i}", "score": 4, "deep_link": f"http://127.0.0.1:{port}/reading?doc=doc_{i}"}
            for i in range(1, 6)
        ],
    }
    srv, th = _start_mock_server(port, state)
    try:
        client = WidgetApiClient(f"http://127.0.0.1:{port}", token="tok_p", timeout=2.0)
        store = SnapshotStore(tmp_path / "st")
        ctrl = WidgetHostController(client, store, include_entry_points=False)
        ctrl.set_plugin_enabled("pending_proposals", False)
        ctrl.set_max_items("today_reading", 2)

        # Reload fresh controller from disk
        ctrl_reloaded = WidgetHostController(client, SnapshotStore(tmp_path / "st"), include_entry_points=False)
        ctrl_reloaded.refresh_all()
        vis = ctrl_reloaded.get_visible_snapshots()
        assert [s.card_id for s in vis] == ["today_reading"]
        assert len(vis[0].items) == 2
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_widget_host_blocks_unsafe_deep_link_schemes(tmp_path: Path):
    opened: list[str] = []
    client = WidgetApiClient("http://127.0.0.1:7788", token="t")
    ctrl = WidgetHostController(
        client,
        SnapshotStore(tmp_path / "st"),
        include_entry_points=False,
        url_opener=lambda u: (opened.append(u), True)[1],
    )
    assert ctrl.open_deep_link("http://127.0.0.1:7788/reading?doc=doc_1") is True
    assert opened == ["http://127.0.0.1:7788/reading?doc=doc_1"]

    for bad_url in ("file:///etc/passwd", "javascript:alert(1)", "ftp://example.com/a", ""):
        with pytest.raises(ValueError):
            ctrl.open_deep_link(bad_url)
    assert len(opened) == 1
