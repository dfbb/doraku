from __future__ import annotations

import ast
import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from doraku.widget.cli import main as widget_cli_main


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_widget_stub(port: int) -> tuple[ThreadingHTTPServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            if self.path.startswith("/api/v1/widgets/cards/today_reading"):
                body: Any = {
                    "card_id": "today_reading",
                    "title": "今日推荐阅读",
                    "badge_count": 1,
                    "updated_at": "2026-12-02T08:00:00Z",
                    "deep_link": f"http://127.0.0.1:{port}/reading",
                    "items": [{"id": "doc_1", "title": "Stdlib Widget Doc", "subtitle": "Zero dep", "score": 5, "deep_link": f"http://127.0.0.1:{port}/reading?doc=doc_1"}],
                }
            elif self.path.startswith("/api/v1/widgets/cards/pending_proposals"):
                body = {
                    "card_id": "pending_proposals",
                    "title": "待审观点提案",
                    "badge_count": 1,
                    "updated_at": "2026-12-02T08:00:00Z",
                    "deep_link": f"http://127.0.0.1:{port}/wiki?tab=proposals",
                    "items": [{"id": "prop_1", "title": "Proposal A", "subtitle": "New view", "deep_link": f"http://127.0.0.1:{port}/wiki?proposal=prop_1"}],
                }
            elif self.path.startswith("/api/v1/predictions/due"):
                body = [{"id": "pred_1", "title": "Due Pred", "statement": "Check metric", "deadline": "2026-12-01", "confidence": 0.8}]
            else:
                body = {"status": "ok"}
            raw = json.dumps(body).encode("utf-8")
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
    return srv, th


def test_widget_cli_once_json_and_plugin_dir(tmp_path: Path, capsys):
    port = _free_port()
    srv, th = _start_widget_stub(port)
    repo_root = Path(__file__).resolve().parents[1]
    try:
        rc = widget_cli_main(
            [
                "--url",
                f"http://127.0.0.1:{port}",
                "--state-dir",
                str(tmp_path / "state"),
                "--plugins-dir",
                str(repo_root / "examples" / "widget_plugins"),
                "--no-entry-points",
                "--once",
                "--json",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["online"] is True
        card_ids = {c["card_id"] for c in payload["cards"]}
        assert card_ids == {"today_reading", "pending_proposals", "due_predictions"}
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_widget_package_uses_stdlib_only():
    widget_dir = Path(__file__).resolve().parents[1] / "src" / "doraku" / "widget"
    stdlib_names = set(sys.stdlib_module_names)
    for py_file in sorted(widget_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in stdlib_names or alias.name.startswith("doraku.widget"), (
                        f"Forbidden non-stdlib import {alias.name!r} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                assert top in stdlib_names or mod.startswith("doraku.widget"), (
                    f"Forbidden non-stdlib import from {mod!r} in {py_file}"
                )


def test_standalone_pyz_runs_with_stdlib_only(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    bundle_path = tmp_path / "doraku-widget.pyz"
    build = subprocess.run(
        ["bash", str(repo_root / "scripts" / "build-widget-bundle.sh"), str(bundle_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, build.stderr
    assert bundle_path.exists()

    port = _free_port()
    srv, th = _start_widget_stub(port)
    try:
        # Execute with -I (isolated mode, ignoring site-packages & PYTHONPATH) to prove 100% stdlib-only!
        run = subprocess.run(
            [
                sys.executable,
                "-I",
                str(bundle_path),
                "--url",
                f"http://127.0.0.1:{port}",
                "--state-dir",
                str(tmp_path / "bundle-state"),
                "--plugins-dir",
                str(repo_root / "examples" / "widget_plugins"),
                "--no-entry-points",
                "--once",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        data = json.loads(run.stdout)
        assert data["online"] is True
        assert {c["card_id"] for c in data["cards"]} == {
            "today_reading",
            "pending_proposals",
            "due_predictions",
        }
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)
