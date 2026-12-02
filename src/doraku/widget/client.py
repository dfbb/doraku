from __future__ import annotations

import http.client
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def resolve_widget_token(token: str | None = None, token_file: Path | None = None) -> str:
    if token and token.strip():
        return token.strip()
    env_tok = os.environ.get("DORAKU_SESSION_TOKEN", "").strip()
    if env_tok:
        return env_tok
    candidates: list[Path] = []
    if token_file is not None:
        candidates.append(Path(token_file))
    env_rt = os.environ.get("DORAKU_RUNTIME_DIR", "").strip()
    if env_rt:
        candidates.append(Path(env_rt) / "state" / "session.token")
    candidates.append(Path.home() / ".local" / "share" / "doraku" / "state" / "session.token")
    for p in candidates:
        if p.is_file():
            val = p.read_text(encoding="utf-8", errors="replace").strip()
            if val:
                return val
    return ""


class WidgetApiClient:
    """Stdlib-only HTTP/SSE client connecting the Desktop Widget host to Doraku daemon."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:7788",
        token: str = "",
        *,
        token_file: Path | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._explicit_token = token.strip()
        self.token_file = Path(token_file) if token_file is not None else None
        self.token = self._explicit_token or resolve_widget_token(None, self.token_file)
        self.timeout = float(timeout)

    def _current_token(self) -> str:
        if self._explicit_token:
            return self._explicit_token
        if self.token_file is not None and self.token_file.is_file():
            val = self.token_file.read_text(encoding="utf-8", errors="replace").strip()
            if val:
                self.token = val
                return val
        return self.token

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = {"Accept": accept, "User-Agent": "DorakuWidget/1.0"}
        tok = self._current_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    def get_json(self, path: str) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        req = urllib.request.Request(url, headers=self._headers("application/json"), method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)

    def check_health(self) -> bool:
        try:
            data = self.get_json("/api/v1/health")
            return isinstance(data, dict) and data.get("status") == "ok"
        except Exception:
            return False

    def iter_sse_events(
        self,
        path: str = "/api/v1/jobs/stream",
        *,
        stop_event: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        parsed = urllib.parse.urlsplit(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(host, port, timeout=self.timeout)
        try:
            conn.request("GET", path, headers=self._headers("text/event-stream"))
            resp = conn.getresponse()
            if resp.status != 200:
                return
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data: "):
                    continue
                try:
                    ev = json.loads(line[6:])
                    if isinstance(ev, dict):
                        yield ev
                except json.JSONDecodeError:
                    continue
        finally:
            conn.close()
