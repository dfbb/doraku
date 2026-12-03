from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from doraku.ingest.cookies import CookieStore, _validate_platform
from doraku.observability.logger import StructuredLogger

_MAX_SESSION_BYTES = 4 * 1024 * 1024


def _default_agent_reach_repo() -> Path:
    override = os.environ.get("DORAKU_AGENT_REACH_REPO", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parents[3] / "3rd" / "refs" / "Agent-Reach"


class AgentReachLoginService:
    """Manage non-blocking Agent-Reach dedicated browser login and CDP/session.json cookie sync."""

    LOGIN_URLS: dict[str, str] = {
        "x": "https://x.com/i/flow/login",
        "zhihu": "https://www.zhihu.com/signin",
        "weibo": "https://weibo.com/newlogin",
        "youtube": "https://accounts.google.com/ServiceLogin?service=youtube",
        "hackernews": "https://news.ycombinator.com/login",
    }

    def __init__(
        self,
        agent_reach_home: Path,
        cookie_store: CookieStore,
        logger: StructuredLogger,
        *,
        agent_reach_repo: Path | None = None,
        display_checker: Callable[[], bool] | None = None,
        chrome_checker: Callable[[], str | None] | None = None,
        browser_starter: Callable[[str], Any] | None = None,
        cdp_cookie_fetcher: Callable[[], Any] | None = None,
    ) -> None:
        self.agent_reach_home = Path(agent_reach_home)
        self.cookie_store = cookie_store
        self.logger = logger
        self.agent_reach_repo = Path(agent_reach_repo) if agent_reach_repo is not None else _default_agent_reach_repo()
        self._display_checker = display_checker or self._default_display_available
        self._chrome_checker = chrome_checker or self._default_chrome_binary
        self._browser_starter = browser_starter or self._default_browser_start
        self._cdp_cookie_fetcher = cdp_cookie_fetcher or self._default_cdp_get_cookies
        self._background_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _default_display_available() -> bool:
        return bool(os.environ.get("DISPLAY", "").strip() or os.environ.get("WAYLAND_DISPLAY", "").strip())

    def _ensure_home_dir(self) -> Path:
        home = self.agent_reach_home
        if home.is_symlink():
            raise ValueError("agent_reach_home cannot be a symlink")
        home.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(home, 0o700)
        return home

    def _has_agent_reach_module(self) -> bool:
        if self.agent_reach_repo.exists():
            return True
        return importlib.util.find_spec("agent_reach") is not None

    def _subprocess_env(self) -> dict[str, str]:
        home = self._ensure_home_dir()
        env = dict(os.environ)
        env["HOME"] = str(home)
        if self.agent_reach_repo.exists():
            repo = str(self.agent_reach_repo)
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{repo}{os.pathsep}{existing_pp}" if existing_pp else repo
        return env

    def _default_chrome_binary(self) -> str | None:
        if not self._has_agent_reach_module():
            return None
        code = (
            "import json; "
            "from agent_reach.runtime.browser import chrome_binary; "
            "print(json.dumps({'chrome': chrome_binary()}))"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=10.0,
                env=self._subprocess_env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout.strip() or "{}")
        except json.JSONDecodeError:
            return None
        chrome = data.get("chrome")
        return str(chrome) if isinstance(chrome, str) and chrome.strip() else None

    def _default_browser_start(self, url: str) -> None:
        if not self._has_agent_reach_module():
            raise RuntimeError(
                f"Agent-Reach unavailable (repo missing at {self.agent_reach_repo} and agent_reach package not found)"
            )
        code = (
            "import sys; "
            "from agent_reach.runtime.browser import start; "
            "start(sys.argv[1])"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code, url],
            capture_output=True,
            text=True,
            timeout=120.0,
            env=self._subprocess_env(),
            check=False,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip().splitlines()
            snippet = err_tail[-1][:200] if err_tail else f"exit {proc.returncode}"
            raise RuntimeError(f"Agent-Reach browser.start failed: {snippet}")

    def _default_cdp_get_cookies(self) -> list[dict[str, Any]] | None:
        if not self._has_agent_reach_module():
            return None
        code = (
            "import json; "
            "from agent_reach.runtime import cdp; "
            "res = cdp.call('Storage.getCookies'); "
            "print(json.dumps(res if res is not None else None))"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=15.0,
                env=self._subprocess_env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        try:
            parsed = json.loads(proc.stdout.strip() or "null")
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, dict):
            cookies = parsed.get("cookies")
            return [c for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else None
        if isinstance(parsed, list):
            return [c for c in parsed if isinstance(c, dict)]
        return None

    def check_browser_ready(self) -> dict[str, Any]:
        display_available = bool(self._display_checker())
        if not display_available:
            return {
                "available": False,
                "display_available": False,
                "chrome_found": False,
                "status": "display_unavailable",
                "hint": (
                    "No graphical display (DISPLAY/WAYLAND_DISPLAY) detected. "
                    "Upload Netscape cookies.txt instead or run Doraku in a desktop session."
                ),
            }

        chrome_path = self._chrome_checker()
        chrome_found = bool(chrome_path)
        if not chrome_found:
            return {
                "available": False,
                "display_available": True,
                "chrome_found": False,
                "status": "setup_required",
                "hint": (
                    "Agent-Reach browser binary not found. Run: "
                    "HOME=3rd/runtime/agent-reach-home 3rd/runtime/venv/bin/agent-reach browser setup"
                ),
            }

        return {
            "available": True,
            "display_available": True,
            "chrome_found": True,
            "status": "ready",
            "hint": "",
        }

    async def _invoke_async_or_sync(self, fn: Callable[..., Any], *args: Any) -> Any:
        if inspect.iscoroutinefunction(fn):
            return await fn(*args)
        result = await asyncio.to_thread(fn, *args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def start_login(self, platform: str) -> dict[str, Any]:
        pid = _validate_platform(platform)
        precheck = await asyncio.to_thread(self.check_browser_ready)
        if not precheck.get("available"):
            self.logger.log(
                "INFO",
                "ingest.agent_reach_login",
                f"login precheck blocked: {precheck.get('status')}",
                plugin_id=pid,
                detail={"status": precheck.get("status")},
            )
            return {**precheck, "ok": False, "platform": pid, "opened_url": None}

        login_url = self.LOGIN_URLS[pid]

        async def _launch() -> None:
            try:
                await self._invoke_async_or_sync(self._browser_starter, login_url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.log(
                    "ERROR",
                    "ingest.agent_reach_login",
                    f"background browser launch failed: {type(exc).__name__}",
                    plugin_id=pid,
                    error_kind="browser_launch_failed",
                    detail={"error": str(exc)[:300]},
                )

        task = asyncio.create_task(_launch())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

        self.logger.log(
            "INFO",
            "ingest.agent_reach_login",
            "launching Agent-Reach dedicated browser for login",
            plugin_id=pid,
            detail={"opened_url": login_url},
        )
        return {
            **precheck,
            "ok": True,
            "status": "launching",
            "platform": pid,
            "opened_url": login_url,
        }

    def _read_session_json_cookies(self) -> list[dict[str, Any]]:
        if self.agent_reach_home.is_symlink():
            raise ValueError("Refusing symlinked agent_reach_home")
        if not self.agent_reach_home.exists():
            return []
        home_resolved = self.agent_reach_home.resolve()
        dot_ar = self.agent_reach_home / ".agent-reach"
        browser_dir = dot_ar / "browser"
        session_path = browser_dir / "session.json"

        for candidate in (dot_ar, browser_dir, session_path):
            if candidate.is_symlink():
                target_resolved = candidate.resolve()
                if not target_resolved.is_relative_to(home_resolved):
                    raise ValueError("Refusing session.json symlink outside agent_reach_home")
                raise ValueError(f"Refusing symlink in Agent-Reach browser path: {candidate.name}")

        if not session_path.exists():
            return []

        st = os.lstat(session_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError("session.json must be a regular file")
        if st.st_size > _MAX_SESSION_BYTES:
            raise ValueError("session.json exceeds 4 MB safety limit")

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(session_path, flags)
        with os.fdopen(fd, "rb") as fh:
            raw_bytes = fh.read(_MAX_SESSION_BYTES + 1)
        if len(raw_bytes) > _MAX_SESSION_BYTES:
            raise ValueError("session.json exceeds 4 MB safety limit")

        try:
            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError:
            self.logger.log(
                "WARN",
                "ingest.agent_reach_login",
                "session.json could not be parsed as JSON",
            )
            return []

        if isinstance(parsed, dict):
            cookies = parsed.get("cookies")
            return [c for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []
        if isinstance(parsed, list):
            return [c for c in parsed if isinstance(c, dict)]
        return []

    async def sync_cookies(self, platform: str) -> dict[str, Any]:
        pid = _validate_platform(platform)
        cdp_cookies = await self._invoke_async_or_sync(self._cdp_cookie_fetcher)
        raw_cookies: list[dict[str, Any]]
        if isinstance(cdp_cookies, list) and len(cdp_cookies) > 0:
            raw_cookies = [c for c in cdp_cookies if isinstance(c, dict)]
            source = "cdp"
        else:
            raw_cookies = await asyncio.to_thread(self._read_session_json_cookies)
            source = "session_json" if raw_cookies else "none"

        imported_count = self.cookie_store.import_cdp_cookies(pid, raw_cookies)
        cookie_status = self.cookie_store.platform_status(pid)

        self.logger.log(
            "INFO",
            "ingest.agent_reach_login",
            "synced cookies from Agent-Reach",
            plugin_id=pid,
            detail={
                "source": source,
                "imported_count": imported_count,
                "valid_count": cookie_status["valid_count"],
                "has_auth": cookie_status["has_auth"],
            },
        )
        return {
            "ok": bool(cookie_status["has_auth"] or imported_count > 0),
            "platform": pid,
            "source": source,
            "imported_count": imported_count,
            "cookie_status": cookie_status,
        }

    async def wait_pending(self) -> None:
        pending = list(self._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        pending = [t for t in self._background_tasks if not t.done()]
        if not pending:
            return
        _, still_pending = await asyncio.wait(pending, timeout=0.2)
        for task in still_pending:
            task.cancel()
        if still_pending:
            await asyncio.gather(*still_pending, return_exceptions=True)
