from __future__ import annotations

import json
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "cookie",
    "authorization",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
)

_DROP_PRIVATE_KEYS = frozenset(
    {
        "raw_body",
        "chat_text",
        "content_body",
        "full_text",
        "transcript",
    }
)

_INLINE_SECRET_PATTERNS = (
    re.compile(r"(Bearer\s+)[^\s\"',;]+", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}\b"),
    re.compile(r"((?:set-)?cookie\s*:\s*)[^\r\n\"']+", re.IGNORECASE),
    re.compile(r"((?:cookie|token|api[_-]?key|password|secret)\s*[=:]\s*)[^\s\"',;]+", re.IGNORECASE),
)

_LOG_FILE_RE = re.compile(r"^doraku-(\d{4}-\d{2}-\d{2})\.jsonl(?:\.(\d+))?$")


def _redact_string(text: str) -> str:
    out = text
    for pat in _INLINE_SECRET_PATTERNS:
        out = pat.sub(r"\1[REDACTED]" if pat.groups else "[REDACTED]", out)
    return out


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    if low.endswith("_tokens") or low.endswith("_tokens_details") or low == "tokens":
        return False
    if low == "key" or low.endswith("_key") or low.endswith("-key"):
        return True
    return any(tok in low for tok in _SENSITIVE_KEY_TOKENS)


def redact_payload(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower() in _DROP_PRIVATE_KEYS:
                continue
            if _is_sensitive_key(key_str):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = redact_payload(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_payload(item) for item in obj]
    if isinstance(obj, str):
        return _redact_string(obj)
    return obj


class StructuredLogger:
    def __init__(
        self,
        log_dir: Path,
        retention_days: int = 14,
        max_bytes: int = 20 * 1024 * 1024,
        mirror_stdout: bool = True,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        self.mirror_stdout = mirror_stdout
        self._debug_modules: set[str] = set()
        self._lock = threading.Lock()

    def set_debug_modules(self, modules: set[str]) -> None:
        with self._lock:
            self._debug_modules = set(modules)

    def _debug_enabled(self, module: str) -> bool:
        if "*" in self._debug_modules or module in self._debug_modules:
            return True
        return any(module.startswith(f"{prefix}.") for prefix in self._debug_modules)

    def _active_file(self, now: datetime) -> Path:
        return self.log_dir / f"doraku-{now.strftime('%Y-%m-%d')}.jsonl"

    def _rotate_if_needed(self, active: Path, incoming_len: int) -> None:
        if not active.exists():
            return
        if active.stat().st_size + incoming_len <= self.max_bytes:
            return
        base_name = active.name
        existing_indices: list[int] = []
        for candidate in self.log_dir.glob(f"{base_name}.*"):
            suffix = candidate.name[len(base_name) + 1 :]
            if suffix.isdigit():
                existing_indices.append(int(suffix))
        for idx in sorted(existing_indices, reverse=True):
            src = self.log_dir / f"{base_name}.{idx}"
            dst = self.log_dir / f"{base_name}.{idx + 1}"
            src.replace(dst)
        active.replace(self.log_dir / f"{base_name}.1")

    def _cleanup_old_files(self, now: datetime) -> None:
        cutoff = (now - timedelta(days=self.retention_days)).date()
        for entry in self.log_dir.iterdir():
            m = _LOG_FILE_RE.match(entry.name)
            if not m:
                continue
            try:
                file_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
            if file_date < cutoff:
                try:
                    entry.unlink()
                except OSError:
                    pass

    def log(
        self,
        level: str,
        module: str,
        msg: str,
        *,
        job_id: str | None = None,
        item_id: str | None = None,
        session_id: str | None = None,
        plugin_id: str | None = None,
        phase: str | None = None,
        duration_ms: int | None = None,
        retry: int | None = None,
        error_kind: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        lvl = level.upper()
        with self._lock:
            if lvl == "DEBUG" and not self._debug_enabled(module):
                return
            now = datetime.now(timezone.utc)
            record: dict[str, Any] = {
                "ts": now.isoformat(),
                "level": lvl,
                "module": module,
                "msg": _redact_string(msg),
            }
            if job_id is not None:
                record["job_id"] = job_id
            if item_id is not None:
                record["item_id"] = item_id
            if session_id is not None:
                record["session_id"] = session_id
            if plugin_id is not None:
                record["plugin_id"] = plugin_id
            if phase is not None:
                record["phase"] = phase
            if duration_ms is not None:
                record["duration_ms"] = duration_ms
            if retry is not None:
                record["retry"] = retry
            if error_kind is not None:
                record["error_kind"] = error_kind
            if detail is not None:
                record["detail"] = redact_payload(detail)

            line = json.dumps(record, ensure_ascii=False) + "\n"
            active = self._active_file(now)
            self._rotate_if_needed(active, len(line.encode("utf-8")))
            with active.open("a", encoding="utf-8") as fh:
                fh.write(line)
            self._cleanup_old_files(now)
            if self.mirror_stdout:
                sys.stdout.write(line)
                sys.stdout.flush()

    def _ordered_log_files(self) -> list[Path]:
        entries: list[tuple[str, int, Path]] = []
        for entry in self.log_dir.iterdir():
            m = _LOG_FILE_RE.match(entry.name)
            if not m:
                continue
            date_str = m.group(1)
            rot = int(m.group(2)) if m.group(2) is not None else 0
            # Higher rotation number is older on the same day, so negate for chronological order.
            entries.append((date_str, -rot, entry))
        entries.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in entries]

    def query(
        self,
        level: str | None = None,
        module: str | None = None,
        job_id: str | None = None,
        source: str | None = None,
        since: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        lvl_filter = level.upper() if level else None
        results: list[dict[str, Any]] = []
        with self._lock:
            files = self._ordered_log_files()
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for raw in lines:
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if lvl_filter and rec.get("level") != lvl_filter:
                    continue
                if module and rec.get("module") != module and not str(rec.get("module", "")).startswith(f"{module}."):
                    continue
                if job_id and rec.get("job_id") != job_id:
                    continue
                if source and rec.get("plugin_id") != source:
                    continue
                if since and str(rec.get("ts", "")) < since:
                    continue
                results.append(rec)
        if limit > 0 and len(results) > limit:
            return results[-limit:]
        return results
