from __future__ import annotations

import socket
import time
from pathlib import Path

import httpx
import yaml

from doraku.config import load_config
from doraku.daemon.service import (
    pid_service_status,
    render_systemd_unit,
    run_doctor,
    start_pid_service,
    stop_pid_service,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_systemd_unit_generation_and_doctor_report(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    unit = render_systemd_unit(
        ctl_script=repo_root / "scripts" / "doraku-ctl.sh",
        vault_dir=tmp_path / "vault",
        runtime_dir=tmp_path / "rt",
    )
    assert f'ExecStart="{repo_root / "scripts" / "doraku-ctl.sh"}" serve' in unit
    assert "Restart=on-failure" in unit
    assert str(tmp_path / "vault") in unit

    cfg = load_config(runtime_dir=tmp_path / "rt")
    cfg.vault_dir = tmp_path / "vault"
    report = run_doctor(cfg=cfg, repo_root=repo_root)
    assert "python" in report and report["python"]["ok"] is True
    assert "pi" in report and report["pi"]["ok"] is True
    assert "vault_writable" in report and report["vault_writable"]["ok"] is True


def test_pid_daemon_start_status_stop_lifecycle(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    port = _free_port()
    cfg = load_config(runtime_dir=tmp_path / "rt")
    cfg.vault_dir = tmp_path / "vault"
    cfg.host = "127.0.0.1"
    cfg.port = port

    started = start_pid_service(cfg, ctl_script=repo_root / "scripts" / "doraku-ctl.sh")
    assert started["running"] is True and started["pid"] > 0

    try:
        healthy = False
        for _ in range(40):
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/api/v1/health", timeout=0.5)
                if r.status_code == 200 and r.json().get("status") == "ok":
                    healthy = True
                    break
            except Exception:
                pass
            time.sleep(0.15)
        assert healthy, "Detached doraku daemon did not become healthy"
        st = pid_service_status(cfg)
        assert st["running"] is True and st["pid"] == started["pid"]
    finally:
        stopped = stop_pid_service(cfg)
        assert stopped["running"] is False


def test_docker_packaging_and_dockerignore_hygiene():
    repo_root = Path(__file__).resolve().parents[1]
    dockerignore = (repo_root / ".dockerignore").read_text(encoding="utf-8")
    assert "3rd/runtime" in dockerignore
    assert "test/" in dockerignore or "test" in dockerignore
    assert "web/node_modules" in dockerignore

    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    assert "fonts-noto-cjk" in dockerfile
    assert "@earendil-works/pi-coding-agent" in dockerfile
    assert "--ignore-scripts" in dockerfile
    assert "DORAKU_HOST=0.0.0.0" in dockerfile
    assert "/data/vault" in dockerfile
    assert "/data/runtime" in dockerfile
    assert "pip install agent-reach" not in dockerfile

    compose = yaml.safe_load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["doraku"]
    assert svc["restart"] == "unless-stopped"
    assert "127.0.0.1:7788:7788" in svc["ports"]
    vols = "\n".join(svc["volumes"])
    assert ":/data/vault" in vols and ":/data/runtime" in vols
    envs = "\n".join(str(e) for e in svc["environment"])
    assert "DEEPSEEK_TOKEN" in envs and "CLAUDE_TOKEN" in envs and "GPT_TOKEN" in envs
