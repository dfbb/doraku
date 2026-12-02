from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from doraku.observability.logger import StructuredLogger

_SANDBOX_EXTENSION_TS = """import path from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function isInsideDir(target: string, root: string): boolean {
  const resolvedTarget = path.resolve(target);
  const resolvedRoot = path.resolve(root);
  return resolvedTarget === resolvedRoot || resolvedTarget.startsWith(resolvedRoot + path.sep);
}

const MUTATING_BASH_RE =
  /(>>?|\\brm\\b|\\bmv\\b|\\bcp\\b|\\btee\\b|\\btruncate\\b|\\bunlink\\b|\\bchmod\\b|\\bchown\\b|\\bsed\\s+-i\\b|\\bmkdir\\b|\\btouch\\b)/i;

export default function (pi: ExtensionAPI) {
  const stagingDir = process.env.DORAKU_STAGING_DIR ? path.resolve(process.env.DORAKU_STAGING_DIR) : "";
  const vaultDir = process.env.DORAKU_VAULT_DIR ? path.resolve(process.env.DORAKU_VAULT_DIR) : "";

  pi.on("tool_call", async (event) => {
    if (!stagingDir) return undefined;

    if (event.toolName === "write" || event.toolName === "edit") {
      const rawPath = String((event.input as Record<string, unknown>)?.path ?? "");
      if (!rawPath) return { block: true, reason: "Doraku sandbox rejected write/edit without path" };
      const target = path.resolve(process.cwd(), rawPath);
      if (!isInsideDir(target, stagingDir)) {
        return {
          block: true,
          reason: `Doraku sandbox denied ${event.toolName} outside staging dir (${stagingDir}): ${target}`,
        };
      }
      return undefined;
    }

    if (event.toolName === "bash" && vaultDir) {
      const cmd = String((event.input as Record<string, unknown>)?.command ?? "");
      if (cmd.includes(vaultDir) && MUTATING_BASH_RE.test(cmd)) {
        return {
          block: true,
          reason: `Doraku sandbox blocked mutating bash command referencing read-only Vault (${vaultDir})`,
        };
      }
    }

    return undefined;
  });
}
"""


def ensure_sandbox_extension(pi_config_dir: Path) -> Path:
    ext_dir = Path(pi_config_dir).resolve() / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    ext_path = ext_dir / "doraku-sandbox-guard.ts"
    if not ext_path.exists() or ext_path.read_text(encoding="utf-8") != _SANDBOX_EXTENSION_TS:
        ext_path.write_text(_SANDBOX_EXTENSION_TS, encoding="utf-8")
    return ext_path


class PiUnavailableError(RuntimeError):
    """Raised when the Pi Agent subprocess fails to start, crashes, or times out."""


@dataclass(slots=True)
class PiRpcEvent:
    type: str
    id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


class PiSandboxPolicy:
    """Two-tier isolation: Vault is strictly read-only; writes are confined to staging_dir."""

    def __init__(self, vault_dir: Path, staging_dir: Path) -> None:
        self.vault_dir = Path(vault_dir).resolve()
        self.staging_dir = Path(staging_dir).resolve()

    def assert_write_allowed(self, target: Path) -> None:
        resolved = Path(target).resolve()
        if resolved == self.staging_dir or self.staging_dir in resolved.parents:
            return
        raise PermissionError(
            f"Pi sandbox denied write outside staging directory ({self.staging_dir}): {resolved}"
        )

    def build_session_env(self, base_env: dict[str, str], pi_config_dir: Path) -> dict[str, str]:
        env = dict(base_env)
        repo_root = Path(__file__).resolve().parents[3]
        rt = repo_root / "3rd" / "runtime"
        candidates = [
            Path(sys.executable).resolve().parent,
            rt / "venv" / "bin",
            rt / "node" / "bin",
            rt / "pi" / "node_modules" / ".bin",
        ]
        extra_paths: list[str] = []
        for p in candidates:
            s = str(p)
            if p.exists() and s not in extra_paths:
                extra_paths.append(s)
        existing_path = env.get("PATH", "")
        env["PATH"] = ":".join([*extra_paths, existing_path]) if existing_path else ":".join(extra_paths)
        env["PI_CODING_AGENT_DIR"] = str(Path(pi_config_dir).resolve())
        env["DORAKU_VAULT_DIR"] = str(self.vault_dir)
        env["DORAKU_STAGING_DIR"] = str(self.staging_dir)
        env["DORAKU_VAULT_READONLY"] = "1"
        return env

    def snapshot_vault_hashes(self) -> dict[str, str]:
        """Take file hash snapshot of all Vault files (including skills & binaries) to detect unauthorized mutation."""
        snap: dict[str, str] = {}
        if not self.vault_dir.exists():
            return snap
        for root_name in ("raw", "wiki", "works", "skills"):
            sub = self.vault_dir / root_name
            if not sub.exists():
                continue
            for p in sub.rglob("*"):
                if not p.is_file():
                    continue
                try:
                    snap[p.relative_to(self.vault_dir).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    continue
        return snap


class PiRpcClient:
    """Headless JSONL RPC client for @earendil-works/pi-coding-agent."""

    def __init__(
        self,
        pi_bin: Path,
        pi_config_dir: Path,
        sandbox: PiSandboxPolicy,
        logger: StructuredLogger,
        *,
        read_timeout: float = 180.0,
        system_prompt: str | None = None,
    ) -> None:
        self.pi_bin = Path(pi_bin)
        self.pi_config_dir = Path(pi_config_dir)
        self.sandbox = sandbox
        self.logger = logger
        self.read_timeout = read_timeout
        self.system_prompt = system_prompt
        self._proc: asyncio.subprocess.Process | None = None

    async def start(self, provider: str, model: str) -> None:
        if not self.pi_bin.exists():
            raise PiUnavailableError(f"Pi binary not found: {self.pi_bin}")
        self.sandbox.staging_dir.mkdir(parents=True, exist_ok=True)
        self.pi_config_dir.mkdir(parents=True, exist_ok=True)
        sandbox_ext = ensure_sandbox_extension(self.pi_config_dir)

        cmd = [
            str(self.pi_bin),
            "--mode",
            "rpc",
            "--no-session",
            "--agent-dir",
            str(self.pi_config_dir.resolve()),
            "--extension",
            str(sandbox_ext),
            "--provider",
            provider,
            "--model",
            model,
        ]
        if self.system_prompt:
            cmd.extend(["--append-system-prompt", self.system_prompt])

        env = self.sandbox.build_session_env(dict(os.environ), self.pi_config_dir)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.sandbox.staging_dir),
                env=env,
            )
        except OSError as exc:
            raise PiUnavailableError(f"Failed to start Pi RPC process: {exc}") from exc

        self.logger.log(
            "INFO",
            "agent.pi_rpc",
            f"started pi rpc ({provider}/{model})",
            detail={"staging_dir": str(self.sandbox.staging_dir)},
        )

    async def prompt(self, text: str) -> AsyncIterator[PiRpcEvent]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise PiUnavailableError("Pi RPC process is not running")
        if self._proc.returncode is not None:
            raise PiUnavailableError(f"Pi RPC process already exited ({self._proc.returncode})")

        vault_before = self.sandbox.snapshot_vault_hashes()
        req_id = f"req-{uuid.uuid4().hex[:10]}"
        cmd_obj = {"id": req_id, "type": "prompt", "message": text}
        try:
            self._proc.stdin.write((json.dumps(cmd_obj, ensure_ascii=False) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise PiUnavailableError(f"Failed to send prompt to Pi RPC: {exc}") from exc

        run_started = False
        try:
            while True:
                try:
                    raw_line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=self.read_timeout)
                except asyncio.TimeoutError as exc:
                    raise PiUnavailableError(f"Pi RPC timed out after {self.read_timeout}s") from exc

                if not raw_line:
                    rc = await self._proc.wait()
                    err_text = ""
                    if self._proc.stderr is not None:
                        err_bytes = await self._proc.stderr.read()
                        err_text = err_bytes.decode("utf-8", errors="replace").strip()[:300]
                    self.logger.log(
                        "ERROR",
                        "agent.pi_rpc",
                        f"pi rpc exited unexpectedly ({rc})",
                        error_kind="pi_crash",
                        detail={"returncode": rc, "stderr": err_text},
                    )
                    raise PiUnavailableError(f"Pi RPC exited unexpectedly (code={rc}): {err_text}")

                line_str = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line_str:
                    continue
                try:
                    record = json.loads(line_str)
                except json.JSONDecodeError:
                    continue

                rec_type = str(record.get("type") or "")
                rec_id = record.get("id")

                # Real Pi RPC streaming text delta
                if rec_type == "message_update":
                    ame = record.get("assistantMessageEvent") or {}
                    if ame.get("type") == "text_delta":
                        yield PiRpcEvent(
                            type="delta",
                            id=rec_id,
                            payload={"delta": str(ame.get("delta") or ""), "raw": record},
                        )
                    else:
                        yield PiRpcEvent(type="event", id=rec_id, payload=record)
                    continue

                if rec_type == "delta":
                    yield PiRpcEvent(type="delta", id=rec_id, payload=record)
                    continue

                if rec_type == "agent_settled":
                    yield PiRpcEvent(type="response", id=req_id, payload={"success": True, "settled": True, "raw": record})
                    break

                if rec_type == "response" and (rec_id == req_id or rec_id is None):
                    success = bool(record.get("success", True))
                    data = record.get("data") or {}
                    disposition = data.get("disposition")
                    if not success:
                        err = str(record.get("error") or "Pi RPC returned failure")
                        raise PiUnavailableError(err)
                    if record.get("command") == "prompt" and disposition == "started":
                        run_started = True
                        yield PiRpcEvent(type="accepted", id=rec_id, payload=record)
                        continue
                    yield PiRpcEvent(type="response", id=rec_id, payload=record)
                    if not run_started:
                        break
                    continue

                yield PiRpcEvent(type=rec_type or "event", id=rec_id, payload=record)
        finally:
            vault_after = self.sandbox.snapshot_vault_hashes()
            if vault_after != vault_before:
                self.logger.log(
                    "ERROR",
                    "agent.pi_rpc",
                    "detected unauthorized Vault mutation during Pi session",
                    error_kind="sandbox_violation",
                )
                raise PermissionError("Unauthorized modification inside read-only Vault detected during Pi run")

    async def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin is not None and not self._proc.stdin.is_closing():
                self._proc.stdin.close()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
        finally:
            self._proc = None
