"""Source plugins: base protocol, Agent-Reach adapter, OPML/RSS poller, M2 placeholders."""

from doraku.ingest.plugins.base import (
    AgentReachAdapter,
    FetchedContent,
    HealthReport,
    ItemRef,
    ListResult,
    SourcePlugin,
    SyncOutcome,
)
from doraku.ingest.plugins.m2_placeholders import (
    M2PlaceholderPlugin,
    create_m2_placeholder_plugins,
    parse_netscape_cookies,
)
from doraku.ingest.plugins.rss import OpmlFeed, RssSourcePlugin, import_opml, parse_opml

__all__ = [
    "AgentReachAdapter",
    "FetchedContent",
    "HealthReport",
    "ItemRef",
    "ListResult",
    "M2PlaceholderPlugin",
    "OpmlFeed",
    "RssSourcePlugin",
    "SourcePlugin",
    "SyncOutcome",
    "create_m2_placeholder_plugins",
    "import_opml",
    "parse_netscape_cookies",
    "parse_opml",
]
