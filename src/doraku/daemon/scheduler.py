from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from doraku.daemon.jobs import JobRunner
from doraku.storage.db import Database


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DaemonScheduler:
    def __init__(
        self,
        db: Database,
        runner: JobRunner,
        *,
        timezone_name: str = "Asia/Shanghai",
        daily_hour: int = 7,
        daily_minute: int = 30,
    ) -> None:
        self.db = db
        self.runner = runner
        self.timezone_name = timezone_name
        self.tz = ZoneInfo(timezone_name)
        self.daily_hour = daily_hour
        self.daily_minute = daily_minute

    def _compute_next_daily_run(self, after_utc: datetime) -> datetime:
        local_now = after_utc.astimezone(self.tz)
        candidate_local = local_now.replace(
            hour=self.daily_hour,
            minute=self.daily_minute,
            second=0,
            microsecond=0,
        )
        if candidate_local <= local_now:
            candidate_local += timedelta(days=1)
        return candidate_local.astimezone(timezone.utc)

    def seed_schedule(
        self,
        name: str,
        *,
        next_run_at: str | None = None,
        cron_expr: str = "",
        enabled: bool = True,
    ) -> None:
        now = _utc_now()
        next_iso = next_run_at or self._compute_next_daily_run(now).isoformat()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO schedules(name, cron_expr, timezone, next_run_at, enabled, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    next_run_at = excluded.next_run_at,
                    timezone = excluded.timezone,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    name,
                    cron_expr or f"{self.daily_minute} {self.daily_hour} * * *",
                    self.timezone_name,
                    next_iso,
                    1 if enabled else 0,
                    now.isoformat(),
                ),
            )

    def seed_default_schedules(self) -> None:
        with self.db.connect() as conn:
            existing = {
                str(r["name"]): r["next_run_at"]
                for r in conn.execute("SELECT name, next_run_at FROM schedules").fetchall()
            }
        for name in ("daily_rss", "daily_bookmarks", "daily_search", "daily_digest"):
            next_val = existing.get(name)
            if name not in existing or not str(next_val or "").strip():
                self.seed_schedule(name)

    def list_due_prediction_ids(self, as_of: date | None = None) -> list[str]:
        ref_date = (as_of or _utc_now().astimezone(self.tz).date()).isoformat()
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id FROM predictions
                WHERE review_status = 'pending' AND deadline <= ?
                ORDER BY deadline ASC
                """,
                (ref_date,),
            ).fetchall()
        return [str(r["id"]) for r in rows]

    def check_due_schedules(self, now: datetime | None = None) -> list[str]:
        current_utc = (now or _utc_now()).astimezone(timezone.utc)
        local_date = current_utc.astimezone(self.tz).date()
        enqueued: list[str] = []

        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE enabled = 1 ORDER BY name"
            ).fetchall()

        _ORDER = {
            "daily_rss": 10,
            "daily_bookmarks": 20,
            "daily_search": 30,
            "daily_digest": 90,
        }
        rows = sorted(rows, key=lambda r: (_ORDER.get(str(r["name"]), 50), str(r["name"])))

        for row in rows:
            name = str(row["name"])
            next_run_str = row["next_run_at"]
            if not next_run_str:
                continue
            next_run_dt = datetime.fromisoformat(str(next_run_str))
            if next_run_dt.tzinfo is None:
                next_run_dt = next_run_dt.replace(tzinfo=timezone.utc)
            if current_utc < next_run_dt:
                continue

            job_id = self.runner.enqueue(
                name,
                {"scheduled_for": next_run_dt.isoformat(), "triggered_at": current_utc.isoformat()},
                dedup_key=f"schedule:{name}",
            )
            enqueued.append(job_id)

            new_next = self._compute_next_daily_run(current_utc)
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE schedules
                    SET last_run_at = ?, last_run_date = ?, next_run_at = ?, updated_at = ?
                    WHERE name = ?
                    """,
                    (
                        current_utc.isoformat(),
                        local_date.isoformat(),
                        new_next.isoformat(),
                        current_utc.isoformat(),
                        name,
                    ),
                )

        due_preds = self.list_due_prediction_ids(as_of=local_date)
        if due_preds:
            self.runner.event_bus.publish(
                {
                    "event": "predictions_due",
                    "prediction_ids": due_preds,
                    "as_of": local_date.isoformat(),
                }
            )

        return enqueued
