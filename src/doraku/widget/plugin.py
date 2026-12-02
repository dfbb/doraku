from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(slots=True)
class WidgetCardItem:
    id: str
    title: str
    subtitle: str = ""
    deep_link: str = ""
    score: int | float | None = None
    badge: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WidgetCardItem:
        return cls(
            id=str(data.get("id") or ""),
            title=str(data.get("title") or ""),
            subtitle=str(data.get("subtitle") or ""),
            deep_link=str(data.get("deep_link") or ""),
            score=data.get("score"),
            badge=str(data.get("badge") or ""),
            meta=dict(data.get("meta") or {}),
        )


@dataclass(slots=True)
class WidgetCardSnapshot:
    card_id: str
    title: str
    badge_count: int
    items: list[WidgetCardItem]
    updated_at: str
    deep_link: str
    stale: bool = False
    last_error: str = ""
    plugin_version: str = "0.1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "title": self.title,
            "badge_count": self.badge_count,
            "items": [item.to_dict() for item in self.items],
            "updated_at": self.updated_at,
            "deep_link": self.deep_link,
            "stale": self.stale,
            "last_error": self.last_error,
            "plugin_version": self.plugin_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WidgetCardSnapshot:
        return cls(
            card_id=str(data.get("card_id") or ""),
            title=str(data.get("title") or ""),
            badge_count=int(data.get("badge_count") or 0),
            items=[WidgetCardItem.from_dict(x) for x in (data.get("items") or []) if isinstance(x, dict)],
            updated_at=str(data.get("updated_at") or ""),
            deep_link=str(data.get("deep_link") or ""),
            stale=bool(data.get("stale", False)),
            last_error=str(data.get("last_error") or ""),
            plugin_version=str(data.get("plugin_version") or "0.1.0"),
        )


@dataclass(frozen=True, slots=True)
class WidgetPluginManifest:
    plugin_id: str
    name: str
    version: str
    required_endpoints: tuple[str, ...]
    refresh_interval_sec: int = 60
    default_max_items: int = 5
    click_target: str = "/"

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "name": self.name,
            "version": self.version,
            "required_endpoints": list(self.required_endpoints),
            "refresh_interval_sec": self.refresh_interval_sec,
            "default_max_items": self.default_max_items,
            "click_target": self.click_target,
        }


@runtime_checkable
class WidgetHttpClientLike(Protocol):
    base_url: str

    def get_json(self, path: str) -> Any: ...


@runtime_checkable
class WidgetPlugin(Protocol):
    manifest: WidgetPluginManifest

    def fetch_card(self, client: WidgetHttpClientLike, *, max_items: int = 5) -> WidgetCardSnapshot: ...
