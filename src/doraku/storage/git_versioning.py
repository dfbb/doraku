from __future__ import annotations

import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_SAFE_TAG_CHAR_RE = re.compile(r"[^A-Za-z0-9._/\-]+")


class VaultGitError(RuntimeError):
    """Raised when a local git versioning operation in the vault fails."""


class VaultGitRepo:
    """Manages local git commits and tags inside the Doraku Markdown vault."""

    def __init__(self, vault_dir: Path, timezone_name: str = "Asia/Shanghai") -> None:
        self.vault_dir = Path(vault_dir)
        self.timezone_name = timezone_name or "Asia/Shanghai"
        self._lock = threading.RLock()

    def _local_timestamp(self) -> str:
        now_utc = datetime.now(timezone.utc)
        try:
            tz = ZoneInfo(self.timezone_name)
            return now_utc.astimezone(tz).strftime("%Y%m%d%H%M%S")
        except Exception:
            return now_utc.astimezone().strftime("%Y%m%d%H%M%S")

    def _run_git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": os.environ.get("LC_ALL") or "C.UTF-8",
        }
        proc = subprocess.run(
            ["git", "-C", str(self.vault_dir), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"git exited with code {proc.returncode}").strip()
            raise VaultGitError(f"git {' '.join(args)} failed: {err}")
        return proc

    def _ensure_gitignore(self) -> None:
        gi_path = self.vault_dir / ".gitignore"
        if not gi_path.exists():
            gi_path.write_text(".DS_Store\n*.tmp.*\n*.bak\n", encoding="utf-8")

    def ensure_repo(self) -> bool:
        """Initialize local git repository inside vault_dir if needed.

        Returns True when a new repository was initialized, False if it already existed.
        """
        with self._lock:
            self.vault_dir.mkdir(parents=True, exist_ok=True)
            git_dir = self.vault_dir / ".git"
            newly_initialized = False
            if not git_dir.exists():
                init_proc = self._run_git("init", "-b", "main", check=False)
                if init_proc.returncode != 0:
                    self._run_git("init", check=True)
                    self._run_git("symbolic-ref", "HEAD", "refs/heads/main", check=False)
                newly_initialized = True

            self._run_git("config", "user.name", "Doraku", check=True)
            self._run_git("config", "user.email", "doraku@local", check=True)
            self._run_git("config", "core.quotepath", "false", check=True)
            self._run_git("config", "commit.gpgsign", "false", check=True)
            self._ensure_gitignore()

            head_proc = self._run_git("rev-parse", "--verify", "HEAD", check=False)
            if head_proc.returncode != 0:
                self._run_git("add", "-A", check=True)
                has_staged = bool(self._run_git("status", "--porcelain", check=True).stdout.strip())
                commit_args = ["commit", "-m", "chore(vault): initial vault snapshot"]
                if not has_staged:
                    commit_args.append("--allow-empty")
                self._run_git(*commit_args, check=True)

            return newly_initialized

    def has_changes(self) -> bool:
        with self._lock:
            if not (self.vault_dir / ".git").exists():
                return False
            proc = self._run_git("status", "--porcelain", check=True)
            return bool(proc.stdout.strip())

    def head_sha(self, *, short: bool = False) -> str:
        with self._lock:
            if not (self.vault_dir / ".git").exists():
                return ""
            args = ["rev-parse", "--short", "HEAD"] if short else ["rev-parse", "HEAD"]
            proc = self._run_git(*args, check=False)
            if proc.returncode != 0:
                return ""
            return proc.stdout.strip()

    def _unique_tag_name(self, base_tag: str) -> str:
        sanitized = _SAFE_TAG_CHAR_RE.sub("-", (base_tag or "snapshot").strip()).strip("-./")
        if not sanitized:
            sanitized = "snapshot"
        existing = {
            line.strip()
            for line in self._run_git("tag", "-l", check=True).stdout.splitlines()
            if line.strip()
        }
        if sanitized not in existing:
            return sanitized
        seq = 2
        while f"{sanitized}-{seq}" in existing:
            seq += 1
        return f"{sanitized}-{seq}"

    def commit_all(
        self,
        message: str,
        *,
        allow_empty: bool = False,
        tag: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.ensure_repo()
            self._run_git("add", "-A", check=True)
            dirty = self.has_changes()
            did_commit = False
            if dirty or allow_empty:
                args = ["commit", "-m", message.strip() or "chore(vault): update"]
                if allow_empty:
                    args.append("--allow-empty")
                self._run_git(*args, check=True)
                did_commit = True

            created_tag: str | None = None
            if tag:
                tag_name = self._unique_tag_name(tag)
                self._run_git("tag", "-a", tag_name, "-m", message.strip() or tag_name, check=True)
                created_tag = tag_name

            return {
                "commit": self.head_sha(),
                "tag": created_tag,
                "changed": did_commit,
            }

    def tag_current(self, tag_prefix: str, message: str = "") -> dict[str, Any]:
        """Commit any pending changes cleanly and create an annotated timestamped tag on HEAD."""
        with self._lock:
            self.ensure_repo()
            self._run_git("add", "-A", check=True)
            if self.has_changes():
                self._run_git("commit", "-m", f"snapshot: before {tag_prefix}", check=True)
            ts = self._local_timestamp()
            tag_name = self._unique_tag_name(f"{tag_prefix}-{ts}")
            tag_msg = (message or f"Snapshot before {tag_prefix}").strip()
            self._run_git("tag", "-a", tag_name, "-m", tag_msg, check=True)
            return {
                "tag": tag_name,
                "commit": self.head_sha(),
            }

    def list_tags(self, limit: int = 50) -> list[dict[str, str]]:
        with self._lock:
            if not (self.vault_dir / ".git").exists():
                return []
            proc = self._run_git(
                "for-each-ref",
                "--sort=-creatordate",
                "--format=%(refname:short)\t%(objectname:short)\t%(creatordate:iso-strict)\t%(contents:subject)",
                "refs/tags",
                check=False,
            )
            if proc.returncode != 0:
                return []
            items: list[dict[str, str]] = []
            for line in proc.stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t", 3)
                items.append(
                    {
                        "name": parts[0] if len(parts) > 0 else "",
                        "commit": parts[1] if len(parts) > 1 else "",
                        "date": parts[2] if len(parts) > 2 else "",
                        "message": parts[3] if len(parts) > 3 else "",
                    }
                )
                if len(items) >= limit:
                    break
            return items

    def list_commits(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if not (self.vault_dir / ".git").exists():
                return []
            proc = self._run_git(
                "log",
                f"-n{max(1, int(limit))}",
                "--format=%H\t%h\t%aI\t%s\t%D",
                check=False,
            )
            if proc.returncode != 0:
                return []
            commits: list[dict[str, Any]] = []
            for line in proc.stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t", 4)
                refs_raw = parts[4] if len(parts) > 4 else ""
                tags: list[str] = []
                for ref in refs_raw.split(","):
                    ref_s = ref.strip()
                    if ref_s.startswith("tag: "):
                        tags.append(ref_s[5:].strip())
                commits.append(
                    {
                        "commit": parts[0] if len(parts) > 0 else "",
                        "short_commit": parts[1] if len(parts) > 1 else "",
                        "date": parts[2] if len(parts) > 2 else "",
                        "message": parts[3] if len(parts) > 3 else "",
                        "tags": tags,
                    }
                )
            return commits
