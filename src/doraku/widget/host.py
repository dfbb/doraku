from __future__ import annotations

import urllib.parse
import webbrowser
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from doraku.widget.client import WidgetApiClient
from doraku.widget.discovery import discover_widget_plugins
from doraku.widget.plugin import WidgetCardSnapshot, WidgetPlugin
from doraku.widget.store import SnapshotStore, WidgetHostConfig


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_safe_http_url(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError(f"Blocked non-string widget deep link: {url!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError(f"Blocked widget deep link containing control characters: {url!r}")
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Blocked non-HTTP(S) widget deep link: {url!r}")
    return cleaned


class WidgetHostController:
    """Manages widget card plugins, refresh lifecycle, offline cache, and safe WebGUI deep links."""

    def __init__(
        self,
        client: WidgetApiClient,
        store: SnapshotStore,
        *,
        plugins_dir: Path | None = None,
        include_entry_points: bool = True,
        url_opener: Callable[[str], bool] | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self._url_opener = url_opener or webbrowser.open
        self.config: WidgetHostConfig = self.store.load_config()
        self.config.base_url = self.client.base_url

        discovery = discover_widget_plugins(plugins_dir=plugins_dir, include_entry_points=include_entry_points)
        self.plugins: dict[str, WidgetPlugin] = discovery.plugins
        self.discovery_errors: list[dict[str, str]] = discovery.errors

        cached_cards, last_synced = self.store.load_snapshots()
        self.snapshots: dict[str, WidgetCardSnapshot] = cached_cards
        self.last_synced_at: str = last_synced
        self.online: bool = False

    def is_plugin_enabled(self, plugin_id: str) -> bool:
        return self.config.enabled_plugins.get(plugin_id, True)

    def get_max_items(self, plugin_id: str) -> int:
        if plugin_id in self.config.max_items:
            return max(1, min(20, int(self.config.max_items[plugin_id])))
        plug = self.plugins.get(plugin_id)
        return plug.manifest.default_max_items if plug else 5

    def list_plugins(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid, plug in self.plugins.items():
            out.append(
                {
                    **plug.manifest.to_dict(),
                    "enabled": self.is_plugin_enabled(pid),
                    "max_items": self.get_max_items(pid),
                }
            )
        return out

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> None:
        if plugin_id not in self.plugins:
            raise KeyError(f"Unknown widget plugin: {plugin_id}")
        self.config.enabled_plugins[plugin_id] = bool(enabled)
        self.store.save_config(self.config)

    def set_max_items(self, plugin_id: str, max_items: int) -> None:
        if plugin_id not in self.plugins:
            raise KeyError(f"Unknown widget plugin: {plugin_id}")
        self.config.max_items[plugin_id] = max(1, min(20, int(max_items)))
        self.store.save_config(self.config)

    def set_always_on_top(self, value: bool) -> None:
        self.config.always_on_top = bool(value)
        self.store.save_config(self.config)

    def refresh_all(self) -> dict[str, Any]:
        errors: dict[str, str] = {}
        any_succeeded = False
        enabled_ids = [pid for pid in self.plugins if self.is_plugin_enabled(pid)]

        for pid in enabled_ids:
            plug = self.plugins[pid]
            max_items = self.get_max_items(pid)
            try:
                snap = plug.fetch_card(self.client, max_items=max_items)
                if not isinstance(snap, WidgetCardSnapshot):
                    raise TypeError(f"Plugin {pid} returned {type(snap).__name__}, expected WidgetCardSnapshot")
                # Validate full JSON serializability inside the isolated try block so malformed plugins never crash host
                snap.stale = False
                snap.last_error = ""
                snap = WidgetCardSnapshot.from_dict(snap.to_dict())
                self.snapshots[pid] = snap
                any_succeeded = True
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                errors[pid] = err_text
                # Preserve previous good snapshot with stale=True; never wipe cached items!
                if pid in self.snapshots:
                    self.snapshots[pid].stale = True
                    self.snapshots[pid].last_error = err_text

        if any_succeeded or (not enabled_ids and self.client.check_health()):
            self.online = True
            self.last_synced_at = _now_iso()
            self.store.save_snapshots(self.snapshots, self.last_synced_at)
        else:
            self.online = False
            # Keep previous self.last_synced_at intact!
            if self.snapshots:
                self.store.save_snapshots(self.snapshots, self.last_synced_at)

        return {
            "online": self.online,
            "last_synced_at": self.last_synced_at,
            "card_count": len(self.get_visible_snapshots()),
            "errors": errors,
        }

    def get_visible_snapshots(self) -> list[WidgetCardSnapshot]:
        visible: list[WidgetCardSnapshot] = []
        for pid in self.plugins:
            if not self.is_plugin_enabled(pid):
                continue
            snap = self.snapshots.get(pid)
            if snap is not None:
                visible.append(snap)
        return visible

    def open_deep_link(self, url: str) -> bool:
        safe_url = validate_safe_http_url(url)
        return bool(self._url_opener(safe_url))
