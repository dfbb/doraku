from __future__ import annotations

from pathlib import Path
from typing import Any

from doraku.ingest.plugins.base import (
    FetchedContent,
    HealthReport,
    ItemRef,
    ListResult,
    SyncOutcome,
)

_M2_PLATFORMS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("zhihu", "Zhihu Bookmarks & Likes", ("zhihu.com",)),
    ("x", "X (Twitter) Bookmarks & Likes", ("x.com", "twitter.com")),
    ("weibo", "Weibo Favorites & Likes", ("weibo.com", "weibo.cn")),
    ("youtube", "YouTube Playlists & Likes", ("youtube.com",)),
    ("hackernews", "Hacker News Favorites & Upvotes", ("news.ycombinator.com",)),
)


def parse_netscape_cookies(cookie_file: Path) -> list[dict[str, Any]]:
    path = Path(cookie_file)
    if not path.exists():
        return []
    cookies: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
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
        domain, flag, cookie_path, secure, expires, name, value = parts[:7]
        cookies.append(
            {
                "domain": domain,
                "include_subdomains": flag.upper() == "TRUE",
                "path": cookie_path,
                "secure": secure.upper() == "TRUE",
                "expires": int(expires) if expires.isdigit() else 0,
                "name": name,
                "value": value,
                "http_only": http_only,
            }
        )
    return cookies


class M2PlaceholderPlugin:
    stage = "M2"

    def __init__(
        self,
        plugin_id: str,
        display_name: str,
        domains: tuple[str, ...],
        *,
        cookie_file: Path | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self.display_name = display_name
        self.domains = domains
        self.cookie_file = cookie_file

    async def check_health(self) -> HealthReport:
        matched = 0
        if self.cookie_file and self.cookie_file.exists():
            cookies = parse_netscape_cookies(self.cookie_file)
            matched = sum(
                1
                for c in cookies
                if any(str(c.get("domain", "")).lower().endswith(d) for d in self.domains)
            )
        return HealthReport(
            plugin_id=self.plugin_id,
            status="planned_m2",
            message=f"{self.display_name} sync is scheduled for M2.",
            details={
                "stage": "M2",
                "cookie_file": str(self.cookie_file) if self.cookie_file else "",
                "cookie_present": matched > 0,
                "matched_cookie_count": matched,
            },
        )

    async def list_new_items(self, cursor: str | None) -> ListResult:
        return ListResult(
            outcome=SyncOutcome.UNAVAILABLE,
            items=[],
            next_cursor=cursor,
            errors=[{"plugin_id": self.plugin_id, "error": "Planned for M2"}],
        )

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        return FetchedContent(
            outcome=SyncOutcome.UNAVAILABLE,
            title=item.title,
            canonical_url=item.url,
            error="Planned for M2",
        )


def create_m2_placeholder_plugins(cookie_file: Path | None = None) -> list[M2PlaceholderPlugin]:
    resolved = cookie_file or (Path(__file__).resolve().parents[4] / "test" / "chrome-cookies.txt")
    return [
        M2PlaceholderPlugin(pid, name, domains, cookie_file=resolved)
        for pid, name, domains in _M2_PLATFORMS
    ]
