from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from doraku.widget.plugin import WidgetCardSnapshot


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


@dataclass(slots=True)
class WidgetHostConfig:
    base_url: str = "http://127.0.0.1:7788"
    enabled_plugins: dict[str, bool] = field(default_factory=dict)
    max_items: dict[str, int] = field(default_factory=dict)
    always_on_top: bool = False
    refresh_interval_sec: int = 60

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "enabled_plugins": dict(self.enabled_plugins),
            "max_items": dict(self.max_items),
            "always_on_top": self.always_on_top,
            "refresh_interval_sec": self.refresh_interval_sec,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WidgetHostConfig:
        return cls(
            base_url=str(data.get("base_url") or "http://127.0.0.1:7788"),
            enabled_plugins={str(k): bool(v) for k, v in (data.get("enabled_plugins") or {}).items()},
            max_items={str(k): int(v) for k, v in (data.get("max_items") or {}).items()},
            always_on_top=bool(data.get("always_on_top", False)),
            refresh_interval_sec=max(5, int(data.get("refresh_interval_sec") or 60)),
        )


class SnapshotStore:
    """Persists widget host settings and offline card snapshots atomically under 0700/0600 permissions."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        self.config_path = self.state_dir / "widget-config.json"
        self.snapshots_path = self.state_dir / "snapshots.json"

    def load_config(self) -> WidgetHostConfig:
        if not self.config_path.exists():
            return WidgetHostConfig()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return WidgetHostConfig.from_dict(raw)
        except Exception:
            pass
        return WidgetHostConfig()

    def save_config(self, cfg: WidgetHostConfig) -> None:
        _atomic_write_json(self.config_path, cfg.to_dict())

    def load_snapshots(self) -> tuple[dict[str, WidgetCardSnapshot], str]:
        if not self.snapshots_path.exists():
            return {}, ""
        try:
            raw = json.loads(self.snapshots_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}, ""
            last_synced = str(raw.get("last_synced_at") or "")
            cards_raw = raw.get("cards") or {}
            cards = {
                str(cid): WidgetCardSnapshot.from_dict(cdata)
                for cid, cdata in cards_raw.items()
                if isinstance(cdata, dict)
            }
            return cards, last_synced
        except Exception:
            return {}, ""

    def save_snapshots(self, snapshots: dict[str, WidgetCardSnapshot], last_synced_at: str) -> None:
        payload = {
            "last_synced_at": last_synced_at,
            "cards": {cid: snap.to_dict() for cid, snap in snapshots.items()},
        }
        _atomic_write_json(self.snapshots_path, payload)
