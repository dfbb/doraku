from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from doraku.ingest.plugins.base import HealthReport, SourcePlugin
from doraku.storage.db import Database


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PluginRegistry:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._sources: dict[str, SourcePlugin] = {}
        self._widgets: dict[str, dict[str, Any]] = {}

    def register_source(self, plugin: SourcePlugin) -> None:
        self._sources[plugin.plugin_id] = plugin
        now = _utc_now_iso()
        default_status = "planned_m2" if plugin.stage == "M2" else "ready"
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO plugins_state(
                    plugin_id, display_name, stage, enabled, status,
                    config_json, last_check_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, '{}', '{}', ?)
                ON CONFLICT(plugin_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    stage = excluded.stage,
                    updated_at = excluded.updated_at
                """,
                (
                    plugin.plugin_id,
                    plugin.display_name,
                    plugin.stage,
                    1 if plugin.stage == "M1" else 0,
                    default_status,
                    now,
                ),
            )

    def register_widget(self, widget_id: str, display_name: str, *, stage: str = "M3") -> None:
        self._widgets[widget_id] = {
            "plugin_id": widget_id,
            "display_name": display_name,
            "stage": stage,
            "kind": "widget",
        }
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO plugins_state(
                    plugin_id, display_name, stage, enabled, status,
                    config_json, last_check_json, updated_at
                ) VALUES (?, ?, ?, 0, 'planned_m3', '{}', '{}', ?)
                ON CONFLICT(plugin_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    stage = excluded.stage,
                    updated_at = excluded.updated_at
                """,
                (widget_id, display_name, stage, now),
            )

    def get_source(self, plugin_id: str) -> SourcePlugin | None:
        return self._sources.get(plugin_id)

    def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE plugins_state SET enabled = ?, updated_at = ? WHERE plugin_id = ?",
                (1 if enabled else 0, now, plugin_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown plugin: {plugin_id}")
            row = conn.execute(
                "SELECT * FROM plugins_state WHERE plugin_id = ?", (plugin_id,)
            ).fetchone()
        return self._row_to_dict(row)

    def list_plugins(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM plugins_state ORDER BY stage, plugin_id"
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def diagnose(self, plugin_id: str) -> HealthReport:
        plugin = self._sources.get(plugin_id)
        if plugin is None:
            if plugin_id in self._widgets:
                w = self._widgets[plugin_id]
                return HealthReport(
                    plugin_id=plugin_id,
                    status="planned_m3",
                    message=f"Widget {w['display_name']} is scheduled for M3.",
                    details={"stage": w["stage"]},
                )
            raise KeyError(f"Unknown plugin: {plugin_id}")

        report = await plugin.check_health()
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE plugins_state
                SET status = ?, last_check_json = ?, updated_at = ?
                WHERE plugin_id = ?
                """,
                (
                    report.status,
                    json.dumps(
                        {
                            "status": report.status,
                            "message": report.message,
                            "details": report.details,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                    plugin_id,
                ),
            )
        return report

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "plugin_id": row["plugin_id"],
            "display_name": row["display_name"],
            "stage": row["stage"],
            "enabled": bool(row["enabled"]),
            "status": row["status"],
            "config": json.loads(row["config_json"] or "{}"),
            "last_check": json.loads(row["last_check_json"] or "{}"),
            "updated_at": row["updated_at"],
        }
