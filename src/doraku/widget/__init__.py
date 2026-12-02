from __future__ import annotations

from doraku.widget.builtin_plugins import (
    PendingProposalsWidgetPlugin,
    TodayReadingWidgetPlugin,
    get_builtin_widget_plugins,
)
from doraku.widget.discovery import DiscoveryResult, discover_widget_plugins
from doraku.widget.plugin import (
    WidgetCardItem,
    WidgetCardSnapshot,
    WidgetPlugin,
    WidgetPluginManifest,
)

__all__ = [
    "DiscoveryResult",
    "PendingProposalsWidgetPlugin",
    "TodayReadingWidgetPlugin",
    "WidgetCardItem",
    "WidgetCardSnapshot",
    "WidgetPlugin",
    "WidgetPluginManifest",
    "discover_widget_plugins",
    "get_builtin_widget_plugins",
]
