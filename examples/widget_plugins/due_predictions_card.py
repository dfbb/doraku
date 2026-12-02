"""Example third-party Doraku Desktop Widget card plugin.

Demonstrates adding a new card ("到期预测复盘") purely by dropping a Python plugin file
into the widget host's plugins directory — ZERO backend business module changes required.
"""

from __future__ import annotations

from datetime import datetime, timezone

from doraku.widget.plugin import (
    WidgetCardItem,
    WidgetCardSnapshot,
    WidgetHttpClientLike,
    WidgetPlugin,
    WidgetPluginManifest,
)


class DuePredictionsWidgetPlugin:
    manifest = WidgetPluginManifest(
        plugin_id="due_predictions",
        name="到期预测复盘",
        version="1.0.0",
        required_endpoints=("/api/v1/predictions/due",),
        refresh_interval_sec=120,
        default_max_items=5,
        click_target="/reading",
    )

    def fetch_card(self, client: WidgetHttpClientLike, *, max_items: int = 5) -> WidgetCardSnapshot:
        limit = max(1, min(int(max_items), 20))
        rows = client.get_json("/api/v1/predictions/due")
        rows_list = list(rows) if isinstance(rows, list) else []
        base = client.base_url.rstrip("/")
        items = [
            WidgetCardItem(
                id=str(p.get("id") or ""),
                title=str(p.get("title") or p.get("id") or ""),
                subtitle=f"截止 {p.get('deadline', '')} · {p.get('statement', '')}".strip(),
                deep_link=f"{base}/reading?tab=predictions",
                badge=f"{int(float(p.get('confidence', 0)) * 100)}%" if p.get("confidence") is not None else "due",
                meta={"deadline": p.get("deadline"), "confidence": p.get("confidence")},
            )
            for p in rows_list[:limit]
        ]
        return WidgetCardSnapshot(
            card_id=self.manifest.plugin_id,
            title=self.manifest.name,
            badge_count=len(rows_list),
            items=items,
            updated_at=datetime.now(timezone.utc).isoformat(),
            deep_link=f"{base}/reading?tab=predictions",
            stale=False,
            last_error="",
            plugin_version=self.manifest.version,
        )


def create_plugins() -> list[WidgetPlugin]:
    return [DuePredictionsWidgetPlugin()]
