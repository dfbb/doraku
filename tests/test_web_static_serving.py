from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig


def test_built_webgui_static_bundle_served_with_injected_token_and_spa_fallback(tmp_path: Path):
    static_dir = Path(__file__).resolve().parents[1] / "src" / "doraku" / "api" / "static"
    assert (static_dir / "index.html").exists(), "Built WebGUI static/index.html must exist"

    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    app = create_app(cfg, enable_scheduler_loop=False)
    with TestClient(app) as client:
        token = (tmp_path / "rt/state/session.token").read_text(encoding="utf-8").strip()

        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert f'content="{token}"' in root_resp.text
        assert "/assets/" in root_resp.text

        for route in ("/reading", "/wiki", "/studio", "/onboarding"):
            r = client.get(route)
            assert r.status_code == 200
            assert f'content="{token}"' in r.text
