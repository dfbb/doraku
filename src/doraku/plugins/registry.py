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

    def register_source(
        self,
        plugin: SourcePlugin,
        *,
        initial_status: str | None = None,
        default_enabled: bool | None = None,
    ) -> None:
        self._sources[plugin.plugin_id] = plugin
        now = _utc_now_iso()
        default_status = initial_status or ("planned_m2" if plugin.stage == "M2" else "ready")
        enabled_val = (1 if plugin.stage == "M1" else 0) if default_enabled is None else (1 if default_enabled else 0)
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
                    status = CASE
                        WHEN plugins_state.status IN ('planned_m2', 'planned_m3') THEN excluded.status
                        ELSE plugins_state.status
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    plugin.plugin_id,
                    plugin.display_name,
                    plugin.stage,
                    enabled_val,
                    default_status,
                    now,
                ),
            )

    def register_widget(
        self,
        widget_id: str,
        display_name: str,
        *,
        stage: str = "M3",
        default_enabled: bool = True,
    ) -> None:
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
                ) VALUES (?, ?, ?, ?, 'ready', '{}', '{}', ?)
                ON CONFLICT(plugin_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    stage = excluded.stage,
                    enabled = CASE
                        WHEN plugins_state.status = 'planned_m3' THEN excluded.enabled
                        ELSE plugins_state.enabled
                    END,
                    status = CASE
                        WHEN plugins_state.status = 'planned_m3' THEN 'ready'
                        ELSE plugins_state.status
                    END,
                    updated_at = excluded.updated_at
                """,
                (widget_id, display_name, stage, 1 if default_enabled else 0, now),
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
            conn.execute(
                "UPDATE sources SET enabled = ?, updated_at = ? WHERE plugin_id = ?",
                (1 if enabled else 0, now, plugin_id),
            )
            row = conn.execute(
                "SELECT * FROM plugins_state WHERE plugin_id = ?", (plugin_id,)
            ).fetchone()
        return self._row_to_dict(row)

    def update_config(self, plugin_id: str, config: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT config_json FROM plugins_state WHERE plugin_id = ?", (plugin_id,)
            ).fetchone()
            if existing is None:
                raise KeyError(f"Unknown plugin: {plugin_id}")
            merged = json.loads(existing["config_json"] or "{}")
            merged.update(config)
            conn.execute(
                "UPDATE plugins_state SET config_json = ?, updated_at = ? WHERE plugin_id = ?",
                (json.dumps(merged, ensure_ascii=False), now, plugin_id),
            )
            row = conn.execute(
                "SELECT * FROM plugins_state WHERE plugin_id = ?", (plugin_id,)
            ).fetchone()
        return self._row_to_dict(row)

    def get_config(self, plugin_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT config_json FROM plugins_state WHERE plugin_id = ?", (plugin_id,)
            ).fetchone()
        if row is None:
            return {}
        return json.loads(row["config_json"] or "{}")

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
                report = HealthReport(
                    plugin_id=plugin_id,
                    status="ready",
                    message=f"Widget {w['display_name']} card provider is ready.",
                    details={"stage": w["stage"], "kind": "widget"},
                )
                now = _utc_now_iso()
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE plugins_state SET status = ?, last_check_json = ?, updated_at = ? WHERE plugin_id = ?",
                        (
                            report.status,
                            json.dumps(
                                {"status": report.status, "message": report.message, "details": report.details},
                                ensure_ascii=False,
                            ),
                            now,
                            plugin_id,
                        ),
                    )
                return report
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
