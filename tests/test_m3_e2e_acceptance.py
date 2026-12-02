from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn

from doraku.api.app import create_app
from doraku.config import DorakuConfig, local_today
from doraku.ingest.dedup import ingest_document
from doraku.storage.markdown import new_id
from doraku.widget.client import WidgetApiClient
from doraku.widget.host import WidgetHostController
from doraku.widget.store import SnapshotStore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _DaemonThread:
    def __init__(self, app: Any, port: int) -> None:
        self.port = port
        self.config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        self.server = uvicorn.Server(self.config)
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/v1/health", timeout=0.5) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("Uvicorn test daemon did not start in time")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


def _seed_data(app: Any, cfg: DorakuConfig, *, title: str, url: str, rank: int = 1, add_prop_and_pred: bool = True) -> dict[str, str]:
    c = app.state.container
    today = local_today(cfg.timezone).isoformat()
    ing = ingest_document(
        c.coord,
        title=title,
        body=f"# {title}\n\nVerified empirical content for M3 acceptance.\n",
        source_type="web",
        channel="rss",
        origin_ref=url,
        published_at="2026-12-01",
        canonical_url=url,
    )
    with c.db.connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO daily_recommendations(rec_date, doc_id, rank_order, score, reason, created_at)
            VALUES (?, ?, ?, ?, ?, '2026-12-02T00:00:00Z')
            """,
            (today, ing.doc_id, rank, 0.95 - rank * 0.05, f"为何今日必读：{title}"),
        )
    out = {"doc_id": ing.doc_id}
    if add_prop_and_pred:
        prop_id = new_id("prop_")
        with c.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO proposals(
                    id, title, proposal_type, status, target_id, old_statement, proposed_statement,
                    evidence_refs_json, applied_methods_json, model_inference_steps, strongest_counter,
                    scope_conditions, verification_plan, rel_path, created_at, updated_at
                ) VALUES (?, 'Agent 沙箱边界观点', 'revise_viewpoint', 'pending', 'vp_1', '旧表述', '新建议表述：严格只读Vault', '[]', '[]', '', '', '', '', ?, '2026-12-02', '2026-12-02')
                """,
                (prop_id, f"wiki/proposals/{prop_id}.md"),
            )
            conn.execute(
                """
                INSERT INTO predictions(
                    id, title, statement, metrics, conditions, deadline, resolution_rule,
                    confidence, review_status, rel_path, created_at, updated_at
                ) VALUES ('pred_m3_due', '到期预测复盘项', '本地小窗零依赖运行', 'zero_deps', 'Python 3.12', '2020-01-01', 'pyz -I pass', 0.9, 'pending', 'wiki/me/predictions/pred_m3_due.md', '2026-01-01', '2026-01-01')
                """
            )
        out["prop_id"] = prop_id
    return out


def test_m3_full_acceptance_real_daemon_offline_recovery_and_third_party_plugin(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    port = _free_port()
    cfg = DorakuConfig(
        host="127.0.0.1",
        port=port,
        vault_dir=tmp_path / "doraku M3 验收库" / "我的 知识库",
        runtime_dir=tmp_path / "doraku M3 运行态",
    )
    app1 = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    daemon1 = _DaemonThread(app1, port)
    daemon1.start()

    seeded = _seed_data(app1, cfg, title="第一篇今日推荐文章", url="https://example.com/m3/1", rank=1, add_prop_and_pred=True)
    token_file = cfg.state_dir / "session.token"
    assert token_file.exists()

    opened_urls: list[str] = []
    client = WidgetApiClient(f"http://127.0.0.1:{port}", token_file=token_file, timeout=3.0)
    store = SnapshotStore(tmp_path / "widget-state")
    ctrl = WidgetHostController(
        client,
        store,
        plugins_dir=repo_root / "examples" / "widget_plugins",
        include_entry_points=False,
        url_opener=lambda u: (opened_urls.append(u), True)[1],
    )

    try:
        # 1. Online refresh with built-ins + third-party DuePredictionsWidgetPlugin (zero backend changes!)
        r1 = ctrl.refresh_all()
        assert r1["online"] is True
        first_sync = r1["last_synced_at"]
        snaps = {s.card_id: s for s in ctrl.get_visible_snapshots()}
        assert set(snaps.keys()) == {"today_reading", "pending_proposals", "due_predictions"}
        assert snaps["today_reading"].items[0].title == "第一篇今日推荐文章"
        assert snaps["pending_proposals"].items[0].subtitle == "新建议表述：严格只读Vault"
        assert snaps["due_predictions"].items[0].title == "到期预测复盘项"

        # 2. Deep-links open safely and return live WebGUI SPA with injected doraku-token
        reading_link = snaps["today_reading"].items[0].deep_link
        proposal_link = snaps["pending_proposals"].items[0].deep_link
        assert f"/reading?doc={seeded['doc_id']}" in reading_link
        assert f"/wiki?proposal={seeded['prop_id']}" in proposal_link
        assert ctrl.open_deep_link(reading_link) is True
        assert ctrl.open_deep_link(proposal_link) is True
        assert len(opened_urls) == 2

        for link in (reading_link, proposal_link):
            with urllib.request.urlopen(link, timeout=3.0) as resp:
                assert resp.status == 200
                html = resp.read().decode("utf-8")
                assert 'name="doraku-token"' in html

        # 3. Enable/disable cards persists cleanly
        ctrl.set_plugin_enabled("pending_proposals", False)
        assert "pending_proposals" not in {s.card_id for s in ctrl.get_visible_snapshots()}
        ctrl.set_plugin_enabled("pending_proposals", True)
        assert "pending_proposals" in {s.card_id for s in ctrl.get_visible_snapshots()}

        # 4. Build and run standalone stdlib-only .pyz bundle against the REAL daemon
        bundle_path = tmp_path / "doraku-widget.pyz"
        build = subprocess.run(
            ["bash", str(repo_root / "scripts" / "build-widget-bundle.sh"), str(bundle_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert build.returncode == 0, build.stderr
        run_pyz = subprocess.run(
            [
                sys.executable,
                "-I",
                str(bundle_path),
                "--url",
                f"http://127.0.0.1:{port}",
                "--token-file",
                str(token_file),
                "--state-dir",
                str(tmp_path / "pyz-state"),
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
        assert run_pyz.returncode == 0, run_pyz.stderr
        pyz_json = json.loads(run_pyz.stdout)
        assert pyz_json["online"] is True
        assert {c["card_id"] for c in pyz_json["cards"]} == {
            "today_reading",
            "pending_proposals",
            "due_predictions",
        }
    finally:
        daemon1.stop()

    # 5. Daemon offline -> cached snapshot preserved with stale=True and original last_synced_at
    r_off = ctrl.refresh_all()
    assert r_off["online"] is False
    assert r_off["last_synced_at"] == first_sync
    snaps_off = {s.card_id: s for s in ctrl.get_visible_snapshots()}
    assert snaps_off["today_reading"].stale is True
    assert snaps_off["today_reading"].items[0].title == "第一篇今日推荐文章"

    # 6. Daemon restarts (with rotated session.token!) + new recommendation -> Widget auto-recovers
    app2 = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)
    daemon2 = _DaemonThread(app2, port)
    daemon2.start()
    try:
        _seed_data(app2, cfg, title="重启后的最新推荐文章", url="https://example.com/m3/2", rank=0, add_prop_and_pred=False)
        r_back = ctrl.refresh_all()
        assert r_back["online"] is True
        snaps_back = {s.card_id: s for s in ctrl.get_visible_snapshots()}
        assert snaps_back["today_reading"].stale is False
        assert snaps_back["today_reading"].items[0].title == "重启后的最新推荐文章"
    finally:
        daemon2.stop()
