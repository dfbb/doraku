from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SUPPORTED_COOKIE_PLATFORMS: dict[str, tuple[str, ...]] = {
    "zhihu": ("zhihu.com",),
    "x": ("x.com", "twitter.com"),
    "weibo": ("weibo.com", "weibo.cn"),
    "youtube": ("youtube.com",),
    "hackernews": ("news.ycombinator.com",),
}
PLATFORM_DOMAINS: dict[str, tuple[str, ...]] = SUPPORTED_COOKIE_PLATFORMS

# Auth-bearing cookie names per platform (if any is present & unexpired -> has_auth=True).
_PLATFORM_AUTH_KEYS: dict[str, tuple[str, ...]] = {
    "zhihu": ("z_c0",),
    "x": ("auth_token", "ct0"),
    "weibo": ("SUB", "SUBP"),
    "youtube": ("SID", "SAPISID", "__Secure-3PSID", "LOGIN_INFO"),
    "hackernews": ("user",),
}


@dataclass(slots=True)
class CookieEntry:
    domain: str
    include_subdomains: bool
    path: str
    secure: bool
    expires: int
    name: str
    value: str
    http_only: bool = False

    def is_expired(self, now_ts: int | None = None) -> bool:
        if self.expires <= 0:
            # Session cookie (expires == 0) is considered active until browser clears it.
            return False
        ref = int(time.time()) if now_ts is None else int(now_ts)
        return self.expires < ref

    def matches_domains(self, domains: tuple[str, ...]) -> bool:
        cleaned = self.domain.lower().lstrip(".")
        for d in domains:
            target = d.lower().lstrip(".")
            if cleaned == target or cleaned.endswith("." + target):
                return True
        return False

    def to_netscape_line(self) -> str:
        prefix = "#HttpOnly_" if self.http_only else ""
        flag = "TRUE" if self.include_subdomains else "FALSE"
        sec = "TRUE" if self.secure else "FALSE"
        return f"{prefix}{self.domain}\t{flag}\t{self.path}\t{sec}\t{self.expires}\t{self.name}\t{self.value}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "include_subdomains": self.include_subdomains,
            "path": self.path,
            "secure": self.secure,
            "expires": self.expires,
            "name": self.name,
            "value": self.value,
            "http_only": self.http_only,
        }


def parse_netscape_cookie_text(text: str) -> list[CookieEntry]:
    cookies: list[CookieEntry] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, flag, cookie_path, secure, expires_str, name, value = parts[:7]
        try:
            expires = int(expires_str)
        except ValueError:
            expires = 0
        cookies.append(
            CookieEntry(
                domain=domain,
                include_subdomains=flag.upper() == "TRUE",
                path=cookie_path,
                secure=secure.upper() == "TRUE",
                expires=expires,
                name=name,
                value=value,
                http_only=http_only,
            )
        )
    return cookies


def parse_netscape_cookies(cookie_file: Path) -> list[dict[str, Any]]:
    path = Path(cookie_file)
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    return [c.to_dict() for c in parse_netscape_cookie_text(text)]


def _validate_platform(platform: str) -> str:
    cleaned = (platform or "").strip().lower()
    if cleaned not in SUPPORTED_COOKIE_PLATFORMS:
        raise ValueError(f"Unsupported cookie platform: {platform!r}")
    return cleaned


def _atomic_write_private(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".cookies.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class CookieStore:
    """Private 0700/0600 cookie jar store under runtime/state/cookies/ (never stored in Vault or logs)."""

    def __init__(self, state_dir: Path, fallback_cookie_file: Path | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.cookies_dir = self.state_dir / "cookies"
        self.fallback_cookie_file = Path(fallback_cookie_file) if fallback_cookie_file else None
        self.cookies_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.cookies_dir, 0o700)
        except OSError:
            pass

    def _platform_file(self, platform: str) -> Path:
        pid = _validate_platform(platform)
        return self.cookies_dir / f"{pid}.txt"

    def import_netscape_text(self, text: str, *, platform: str | None = None) -> dict[str, int]:
        entries = parse_netscape_cookie_text(text)
        target_platforms = [_validate_platform(platform)] if platform else list(SUPPORTED_COOKIE_PLATFORMS)
        counts: dict[str, int] = {}
        for pid in target_platforms:
            domains = SUPPORTED_COOKIE_PLATFORMS[pid]
            matched = [e for e in entries if e.matches_domains(domains)]
            counts[pid] = len(matched)
            if matched or platform is not None:
                lines = ["# Netscape HTTP Cookie File", *[e.to_netscape_line() for e in matched], ""]
                _atomic_write_private(self._platform_file(pid), "\n".join(lines))
        return counts

    def import_netscape_file(self, path: Path, *, platform: str | None = None) -> dict[str, int]:
        src = Path(path)
        if not src.exists():
            raise FileNotFoundError(f"Cookie file not found: {src}")
        return self.import_netscape_text(src.read_text(encoding="utf-8", errors="replace"), platform=platform)

    def import_cdp_cookies(
        self,
        platform: str,
        cdp_cookies: list[dict[str, Any]],
        *,
        now_ts: int | None = None,
    ) -> int:
        """Filter, convert, and atomically store unexpired CDP cookies for a single platform."""
        pid = _validate_platform(platform)
        domains = PLATFORM_DOMAINS[pid]
        matched: list[CookieEntry] = []
        for raw in cdp_cookies:
            if not isinstance(raw, dict):
                continue
            domain = str(raw.get("domain") or "").strip()
            name = str(raw.get("name") or "").strip()
            value = str(raw.get("value") if raw.get("value") is not None else "")
            cookie_path = str(raw.get("path") or "/")
            if not domain or not name:
                continue
            if any(ch in field for field in (domain, cookie_path, name, value) for ch in ("\r", "\n", "\t", "\x00")):
                continue

            raw_expires = raw.get("expires")
            if bool(raw.get("session", False)) or raw_expires is None:
                expires = 0
            else:
                try:
                    exp_val = float(raw_expires)
                except (TypeError, ValueError):
                    exp_val = 0.0
                expires = int(exp_val) if exp_val > 0 else 0

            entry = CookieEntry(
                domain=domain,
                include_subdomains=domain.startswith("."),
                path=cookie_path,
                secure=bool(raw.get("secure", False)),
                expires=expires,
                name=name,
                value=value,
                http_only=bool(raw.get("httpOnly", raw.get("http_only", False))),
            )
            if not entry.matches_domains(domains):
                continue
            if entry.is_expired(now_ts=now_ts):
                continue
            matched.append(entry)

        if matched:
            lines = ["# Netscape HTTP Cookie File", *[e.to_netscape_line() for e in matched], ""]
            _atomic_write_private(self._platform_file(pid), "\n".join(lines))
        return len(matched)

    def _load_platform_raw(self, platform: str) -> tuple[list[CookieEntry], str]:
        pid = _validate_platform(platform)
        pf = self._platform_file(pid)
        if pf.exists():
            entries = parse_netscape_cookie_text(pf.read_text(encoding="utf-8", errors="replace"))
            return entries, "imported"
        if self.fallback_cookie_file and self.fallback_cookie_file.exists():
            domains = SUPPORTED_COOKIE_PLATFORMS[pid]
            all_entries = parse_netscape_cookie_text(
                self.fallback_cookie_file.read_text(encoding="utf-8", errors="replace")
            )
            matched = [e for e in all_entries if e.matches_domains(domains)]
            if matched:
                return matched, "fallback_file"
        return [], "none"

    def get_platform_cookies(self, platform: str, *, now_ts: int | None = None) -> list[CookieEntry]:
        entries, _ = self._load_platform_raw(platform)
        return [e for e in entries if not e.is_expired(now_ts=now_ts)]

    def cookie_header_for(self, platform: str, *, now_ts: int | None = None) -> str:
        valid = self.get_platform_cookies(platform, now_ts=now_ts)
        # Keep last occurrence per cookie name so more specific cookies override older ones.
        dedup: dict[str, str] = {}
        for entry in valid:
            dedup[entry.name] = entry.value
        return "; ".join(f"{k}={v}" for k, v in dedup.items())

    def cookie_map_for(self, platform: str, *, now_ts: int | None = None) -> dict[str, str]:
        valid = self.get_platform_cookies(platform, now_ts=now_ts)
        return {entry.name: entry.value for entry in valid}

    def export_netscape_for_platform(self, platform: str) -> Path | None:
        pid = _validate_platform(platform)
        pf = self._platform_file(pid)
        if pf.exists():
            try:
                os.chmod(pf, 0o600)
            except OSError:
                pass
            return pf
        entries, source = self._load_platform_raw(pid)
        if not entries or source == "none":
            return None
        out = self.cookies_dir / f".{pid}-export.txt"
        lines = ["# Netscape HTTP Cookie File", *[e.to_netscape_line() for e in entries], ""]
        _atomic_write_private(out, "\n".join(lines))
        return out

    def platform_status(self, platform: str, *, now_ts: int | None = None) -> dict[str, Any]:
        pid = _validate_platform(platform)
        entries, source = self._load_platform_raw(pid)
        valid = [e for e in entries if not e.is_expired(now_ts=now_ts)]
        expired = [e for e in entries if e.is_expired(now_ts=now_ts)]
        valid_names = {e.name for e in valid}
        auth_keys = _PLATFORM_AUTH_KEYS.get(pid, ())
        if pid == "x":
            has_auth = "auth_token" in valid_names and "ct0" in valid_names
        elif auth_keys:
            has_auth = any(k in valid_names for k in auth_keys)
        else:
            has_auth = len(valid) > 0
        return {
            "platform": pid,
            "source": source,
            "total_count": len(entries),
            "valid_count": len(valid),
            "expired_count": len(expired),
            "has_auth": has_auth,
            "auth_keys_present": sorted(k for k in auth_keys if k in valid_names),
        }

    def all_statuses(self, *, now_ts: int | None = None) -> dict[str, dict[str, Any]]:
        return {pid: self.platform_status(pid, now_ts=now_ts) for pid in SUPPORTED_COOKIE_PLATFORMS}

    def clear_platform(self, platform: str) -> bool:
        pid = _validate_platform(platform)
        removed = False
        for candidate in (self._platform_file(pid), self.cookies_dir / f".{pid}-export.txt"):
            if candidate.exists():
                candidate.unlink()
                removed = True
        return removed
