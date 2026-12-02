from __future__ import annotations

from datetime import datetime, timezone

from doraku.widget.plugin import (
    WidgetCardItem,
    WidgetCardSnapshot,
    WidgetHttpClientLike,
    WidgetPlugin,
    WidgetPluginManifest,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TodayReadingWidgetPlugin:
    manifest = WidgetPluginManifest(
        plugin_id="today_reading",
        name="今日推荐阅读",
        version="1.0.0",
        required_endpoints=("/api/v1/widgets/cards/today_reading",),
        refresh_interval_sec=60,
        default_max_items=5,
        click_target="/reading",
    )

    def fetch_card(self, client: WidgetHttpClientLike, *, max_items: int = 5) -> WidgetCardSnapshot:
        limit = max(1, min(int(max_items), 20))
        payload = client.get_json(f"/api/v1/widgets/cards/today_reading?limit={limit}")
        raw_items = list(payload.get("items") or [])[:limit]
        items = [
            WidgetCardItem(
                id=str(x.get("id") or ""),
                title=str(x.get("title") or ""),
                subtitle=str(x.get("subtitle") or ""),
                deep_link=str(x.get("deep_link") or f"{client.base_url}/reading"),
                score=x.get("score"),
                badge=f"{x['score']}★" if x.get("score") is not None else "",
                meta={
                    "published_at": x.get("published_at"),
                    "source_type": x.get("source_type"),
                },
            )
            for x in raw_items
        ]
        return WidgetCardSnapshot(
            card_id=self.manifest.plugin_id,
            title=str(payload.get("title") or self.manifest.name),
            badge_count=int(payload.get("badge_count") or len(items)),
            items=items,
            updated_at=str(payload.get("updated_at") or _now_iso()),
            deep_link=str(payload.get("deep_link") or f"{client.base_url}/reading"),
            stale=False,
            last_error="",
            plugin_version=self.manifest.version,
        )


class PendingProposalsWidgetPlugin:
    manifest = WidgetPluginManifest(
        plugin_id="pending_proposals",
        name="待审观点提案",
        version="1.0.0",
        required_endpoints=("/api/v1/widgets/cards/pending_proposals",),
        refresh_interval_sec=60,
        default_max_items=5,
        click_target="/wiki?tab=proposals",
    )

    def fetch_card(self, client: WidgetHttpClientLike, *, max_items: int = 5) -> WidgetCardSnapshot:
        limit = max(1, min(int(max_items), 20))
        payload = client.get_json(f"/api/v1/widgets/cards/pending_proposals?limit={limit}")
        raw_items = list(payload.get("items") or [])[:limit]
        items = [
            WidgetCardItem(
                id=str(x.get("id") or ""),
                title=str(x.get("title") or ""),
                subtitle=str(x.get("subtitle") or x.get("proposed_statement") or ""),
                deep_link=str(x.get("deep_link") or f"{client.base_url}/wiki?tab=proposals"),
                badge=str(x.get("proposal_type") or "proposal"),
                meta={
                    "old_statement": str(x.get("old_statement") or ""),
                    "proposal_type": str(x.get("proposal_type") or ""),
                },
            )
            for x in raw_items
        ]
        return WidgetCardSnapshot(
            card_id=self.manifest.plugin_id,
            title=str(payload.get("title") or self.manifest.name),
            badge_count=int(payload.get("badge_count") or len(items)),
            items=items,
            updated_at=str(payload.get("updated_at") or _now_iso()),
            deep_link=str(payload.get("deep_link") or f"{client.base_url}/wiki?tab=proposals"),
            stale=False,
            last_error="",
            plugin_version=self.manifest.version,
        )


def get_builtin_widget_plugins() -> list[WidgetPlugin]:
    return [TodayReadingWidgetPlugin(), PendingProposalsWidgetPlugin()]
