from __future__ import annotations

import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from doraku.config import DorakuConfig, resolve_secret
from doraku.ingest.plugins.base import AgentReachAdapter
from doraku.observability.logger import StructuredLogger


def _ensure_linux() -> None:
    if platform.system() != "Linux":
        raise RuntimeError("Doraku daemon service only supports Linux. Use Docker Compose on macOS.")


def _pid_file(cfg: DorakuConfig) -> Path:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    return cfg.state_dir / "dorakud.pid"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _systemd_user_available() -> bool:
    if not shutil.which("systemctl"):
        return False
    res = subprocess.run(
        ["systemctl", "--user", "show-environment"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def _systemd_escape(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def render_systemd_unit(
    *,
    ctl_script: Path,
    vault_dir: Path,
    runtime_dir: Path,
    host: str = "127.0.0.1",
    port: int = 7788,
) -> str:
    return (
        "[Unit]\n"
        "Description=Doraku Personal Research & Writing Workbench Daemon\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f'Environment="DORAKU_VAULT_DIR={_systemd_escape(vault_dir)}"\n'
        f'Environment="DORAKU_RUNTIME_DIR={_systemd_escape(runtime_dir)}"\n'
        f"Environment=DORAKU_HOST={host}\n"
        f"Environment=DORAKU_PORT={port}\n"
        f'ExecStart="{_systemd_escape(ctl_script)}" serve\n'
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def systemd_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "doraku.service"


def install_service(cfg: DorakuConfig, *, ctl_script: Path) -> dict[str, Any]:
    _ensure_linux()
    unit_text = render_systemd_unit(
        ctl_script=ctl_script,
        vault_dir=cfg.vault_dir,
        runtime_dir=cfg.runtime_dir,
        host=cfg.host,
        port=cfg.port,
    )
    unit_file = systemd_unit_path()
    unit_file.parent.mkdir(parents=True, exist_ok=True)
    unit_file.write_text(unit_text, encoding="utf-8")

    if _systemd_user_available():
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "--user", "enable", "doraku.service"], check=False)
        return {"mode": "systemd", "unit_path": str(unit_file), "installed": True}
    return {
        "mode": "pid_fallback",
        "unit_path": str(unit_file),
        "installed": True,
        "note": "systemd --user is not active in this session; service start/stop will use PID daemon fallback.",
    }


def uninstall_service(cfg: DorakuConfig) -> dict[str, Any]:
    _ensure_linux()
    if _systemd_user_available():
        subprocess.run(["systemctl", "--user", "disable", "--now", "doraku.service"], check=False)
    else:
        stop_pid_service(cfg)
    unit_file = systemd_unit_path()
    if unit_file.exists():
        unit_file.unlink()
    if _systemd_user_available():
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return {"uninstalled": True}


def start_pid_service(cfg: DorakuConfig, *, ctl_script: Path) -> dict[str, Any]:
    _ensure_linux()
    existing = pid_service_status(cfg)
    if existing["running"]:
        return existing

    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    stdout_log = cfg.logs_dir / "daemon-stdout.log"

    env = dict(os.environ)
    env["DORAKU_VAULT_DIR"] = str(cfg.vault_dir)
    env["DORAKU_RUNTIME_DIR"] = str(cfg.runtime_dir)
    env["DORAKU_HOST"] = cfg.host
    env["DORAKU_PORT"] = str(cfg.port)

    cmd = [str(ctl_script), "serve"] if ctl_script.exists() else [sys.executable, "-m", "doraku.daemon.cli", "serve"]
    with stdout_log.open("ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=env,
            start_new_session=True,
        )
    _pid_file(cfg).write_text(f"{proc.pid}\n", encoding="utf-8")
    return {"mode": "pid", "running": True, "pid": proc.pid, "log": str(stdout_log)}


def pid_service_status(cfg: DorakuConfig) -> dict[str, Any]:
    pf = _pid_file(cfg)
    if not pf.exists():
        return {"mode": "pid", "running": False, "pid": None}
    raw = pf.read_text(encoding="utf-8").strip()
    if not raw.isdigit():
        return {"mode": "pid", "running": False, "pid": None}
    pid = int(raw)
    alive = _is_pid_alive(pid)
    if not alive:
        try:
            pf.unlink()
        except OSError:
            pass
        return {"mode": "pid", "running": False, "pid": None}
    return {"mode": "pid", "running": True, "pid": pid}


def stop_pid_service(cfg: DorakuConfig) -> dict[str, Any]:
    st = pid_service_status(cfg)
    pid = st.get("pid")
    if not st["running"] or not pid:
        return {"mode": "pid", "running": False, "pid": None}

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for _ in range(30):
        if not _is_pid_alive(pid):
            break
        time.sleep(0.1)
    if _is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        time.sleep(0.1)

    pf = _pid_file(cfg)
    if pf.exists():
        try:
            pf.unlink()
        except OSError:
            pass
    return {"mode": "pid", "running": False, "pid": None}


def start_service(cfg: DorakuConfig, *, ctl_script: Path) -> dict[str, Any]:
    _ensure_linux()
    if _systemd_user_available() and systemd_unit_path().exists():
        subprocess.run(["systemctl", "--user", "start", "doraku.service"], check=True)
        return {"mode": "systemd", "running": True}
    return start_pid_service(cfg, ctl_script=ctl_script)


def stop_service(cfg: DorakuConfig) -> dict[str, Any]:
    _ensure_linux()
    if _systemd_user_available() and systemd_unit_path().exists():
        subprocess.run(["systemctl", "--user", "stop", "doraku.service"], check=False)
        return {"mode": "systemd", "running": False}
    return stop_pid_service(cfg)


def service_status(cfg: DorakuConfig) -> dict[str, Any]:
    _ensure_linux()
    if _systemd_user_available() and systemd_unit_path().exists():
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "doraku.service"],
            capture_output=True,
            text=True,
            check=False,
        )
        return {"mode": "systemd", "running": res.returncode == 0, "state": res.stdout.strip()}
    return pid_service_status(cfg)


def run_doctor(*, cfg: DorakuConfig, repo_root: Path) -> dict[str, Any]:
    pi_bin = cfg.resolved_pi_bin()
    ar_home = cfg.resolved_agent_reach_home()
    ar_bin = repo_root / "3rd" / "runtime" / "venv" / "bin" / "agent-reach"
    if not ar_bin.exists():
        which_ar = shutil.which("agent-reach")
        if which_ar:
            ar_bin = Path(which_ar)

    vault_ok = False
    vault_err = ""
    try:
        cfg.vault_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.vault_dir / ".doraku-write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        vault_ok = True
    except OSError as exc:
        vault_err = str(exc)

    ar_home_ok = False
    ar_home_err = ""
    try:
        adapter = AgentReachAdapter(
            ar_home,
            StructuredLogger(cfg.logs_dir, mirror_stdout=False),
            binary_path=ar_bin,
        )
        adapter.validate_runtime_home()
        ar_home_ok = True
    except Exception as exc:
        ar_home_err = str(exc)

    packaged_static = Path(__file__).resolve().parent.parent / "api" / "static" / "index.html"
    repo_static = repo_root / "src" / "doraku" / "api" / "static" / "index.html"
    return {
        "os": {"ok": platform.system() == "Linux", "value": f"{platform.system()} {platform.machine()}"},
        "python": {
            "ok": sys.version_info >= (3, 12),
            "value": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        },
        "pi": {"ok": pi_bin.exists(), "path": str(pi_bin)},
        "agent_reach": {"ok": ar_bin.exists() and ar_home_ok, "path": str(ar_bin), "error": ar_home_err},
        "vault_writable": {"ok": vault_ok, "path": str(cfg.vault_dir), "error": vault_err},
        "secrets": {
            "DEEPSEEK_TOKEN": bool(resolve_secret("DEEPSEEK_TOKEN", cfg.runtime_dir)),
            "CLAUDE_TOKEN": bool(resolve_secret("CLAUDE_TOKEN", cfg.runtime_dir)),
            "GPT_TOKEN": bool(resolve_secret("GPT_TOKEN", cfg.runtime_dir)),
        },
        "static_webgui": {
            "ok": packaged_static.exists() or repo_static.exists(),
        },
    }
