from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from doraku.observability.logger import StructuredLogger


class SyncOutcome(str, Enum):
    ZERO_NEW = "zero_new"
    SUCCESS = "success"
    PARTIAL_SUCCESS = "partial_success"
    CONTENT_FETCH_FAILED = "content_fetch_failed"
    AUTH_EXPIRED = "auth_expired"
    RATE_LIMITED = "rate_limited"
    DEPENDENCY_MISSING = "dependency_missing"
    UNAVAILABLE = "unavailable"


@dataclass(slots=True)
class ItemRef:
    external_id: str
    title: str
    url: str
    source_id: str = ""
    published_at: str | None = None
    summary: str = ""
    author: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ListResult:
    outcome: SyncOutcome
    items: list[ItemRef] = field(default_factory=list)
    next_cursor: str | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class FetchedContent:
    outcome: SyncOutcome
    title: str = ""
    body: str = ""
    canonical_url: str = ""
    author: str = ""
    published_at: str | None = None
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class HealthReport:
    plugin_id: str
    status: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class SourcePlugin(Protocol):
    plugin_id: str
    display_name: str
    stage: str

    async def check_health(self) -> HealthReport: ...

    async def list_new_items(self, cursor: str | None) -> ListResult: ...

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent: ...


class AgentReachAdapter:
    """Isolated wrapper for local-source Agent-Reach CLI forbidding symlink HOME paths."""

    def __init__(
        self,
        runtime_dir: Path,
        logger: StructuredLogger,
        binary_path: Path | None = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.logger = logger
        self.binary_path = binary_path or (
            Path(__file__).resolve().parents[4] / "3rd" / "runtime" / "venv" / "bin" / "agent-reach"
        )

    def validate_runtime_home(self) -> Path:
        candidate = self.runtime_dir
        # Inspect the path and every ancestor component for symlinks (Agent-Reach PrivatePathError rule).
        current = candidate if candidate.is_absolute() else Path.cwd() / candidate
        parts_to_check = [current, *current.parents]
        for p in parts_to_check:
            if p.is_symlink():
                raise RuntimeError(f"Agent-Reach HOME path contains a symlink: {p}")
        current.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(current, 0o700)
        except OSError:
            pass
        return current

    async def run_cli(self, args: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
        safe_home = self.validate_runtime_home()
        if not self.binary_path.exists():
            return {"returncode": 127, "stdout": "", "stderr": f"Agent-Reach binary not found at {self.binary_path}"}
        env = dict(os.environ)
        env["HOME"] = str(safe_home)
        proc = await asyncio.create_subprocess_exec(
            str(self.binary_path),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return {"returncode": 124, "stdout": "", "stderr": f"Agent-Reach timed out after {timeout}s"}
        return {
            "returncode": int(proc.returncode or 0),
            "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
        }

    async def run(self, channel: str, action: str, args: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
        safe_home = self.validate_runtime_home()
        if not self.binary_path.exists():
            raise RuntimeError(f"Agent-Reach binary not found at {self.binary_path}")

        env = dict(os.environ)
        env["HOME"] = str(safe_home)
        cmd = [str(self.binary_path), channel, action, *args]
        self.logger.log("INFO", "ingest.agent_reach", f"invoking {channel} {action}", plugin_id=channel)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError(f"Agent-Reach timed out after {timeout}s")

        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        parsed_json: dict[str, Any] | None = None
        if out_text:
            try:
                raw_parsed = json.loads(out_text)
                if isinstance(raw_parsed, dict):
                    parsed_json = raw_parsed
            except json.JSONDecodeError:
                parsed_json = None

        if proc.returncode != 0:
            # Agent-Reach writes structured error envelopes (e.g. NEED_LOGIN / NEED_SETUP) to stdout with exit 1.
            if parsed_json is not None and parsed_json.get("ok") is False:
                self.logger.log(
                    "WARN",
                    "ingest.agent_reach",
                    f"agent-reach returned error envelope ({proc.returncode})",
                    plugin_id=channel,
                    error_kind=str((parsed_json.get("error") or {}).get("code") or "agent_reach_error"),
                )
                return parsed_json
            err_detail = (err_text or out_text)[:400]
            self.logger.log(
                "ERROR",
                "ingest.agent_reach",
                f"agent-reach exited {proc.returncode}",
                plugin_id=channel,
                error_kind="subprocess_error",
                detail={"output": err_detail},
            )
            raise RuntimeError(f"Agent-Reach failed ({proc.returncode}): {err_detail[:200]}")

        if parsed_json is not None:
            return parsed_json
        try:
            parsed = json.loads(out_text)
            return parsed if isinstance(parsed, dict) else {"data": parsed}
        except json.JSONDecodeError:
            return {"raw_output": out_text}
