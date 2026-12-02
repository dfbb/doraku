from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from doraku.observability.logger import StructuredLogger
from doraku.storage.db import Database
from doraku.storage.markdown import new_id


class JobPhase(str, Enum):
    DISCOVERED = "discovered"
    FETCHED = "fetched"
    CONVERTED = "converted"
    RATED = "rated"
    COMPILED = "compiled"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobEventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def publish(self, event: dict[str, Any]) -> None:
        enriched = dict(event)
        enriched.setdefault("ts", _utc_now_iso())
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(enriched)
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        try:
            while True:
                ev = await queue.get()
                yield ev
        finally:
            self._subscribers.discard(queue)


class JobContext:
    def __init__(self, runner: JobRunner, job_id: str, job_type: str, payload: dict[str, Any]) -> None:
        self.runner = runner
        self.job_id = job_id
        self.job_type = job_type
        self.payload = payload

    def is_phase_done(self, item_key: str, phase: JobPhase) -> bool:
        return self.runner.is_phase_done(self.job_id, item_key, phase)

    def mark_phase_done(self, item_key: str, phase: JobPhase, detail: dict[str, Any] | None = None) -> None:
        self.runner.mark_phase_done(self.job_id, item_key, phase, detail=detail)

    def mark_item_retry_pending(self, item_key: str, phase: JobPhase, error: str) -> None:
        self.runner.mark_item_retry_pending(self.job_id, item_key, phase, error)

    def update_progress(self, current: int, total: int, message: str = "") -> None:
        self.runner.update_progress(self.job_id, current, total, message=message)


JobHandler = Callable[[JobContext], Awaitable[dict[str, Any] | None]]


class JobRunner:
    def __init__(
        self,
        db: Database,
        logger: StructuredLogger,
        event_bus: JobEventBus,
    ) -> None:
        self.db = db
        self.logger = logger
        self.event_bus = event_bus
        self._handlers: dict[str, JobHandler] = {}
        self._run_lock = asyncio.Lock()

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        self._handlers[job_type] = handler

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any] | None = None,
        dedup_key: str | None = None,
    ) -> str:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            if dedup_key:
                existing = conn.execute(
                    """
                    SELECT id FROM jobs
                    WHERE dedup_key = ? AND status IN ('queued', 'running')
                    LIMIT 1
                    """,
                    (dedup_key,),
                ).fetchone()
                if existing:
                    return str(existing["id"])

            job_id = new_id("job_")
            conn.execute(
                """
                INSERT INTO jobs(
                    id, job_type, status, dedup_key, payload_json, result_json,
                    error_msg, progress_current, progress_total, created_at, updated_at
                ) VALUES (?, ?, 'queued', ?, ?, '{}', '', 0, 0, ?, ?)
                """,
                (
                    job_id,
                    job_type,
                    dedup_key,
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        self.event_bus.publish({"event": "job_queued", "job_id": job_id, "job_type": job_type, "status": "queued"})
        return job_id

    def mark_job_running(self, job_id: str) -> None:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'running', started_at = COALESCE(started_at, ?), updated_at = ? WHERE id = ?",
                (now, now, job_id),
            )
        self.event_bus.publish({"event": "job_running", "job_id": job_id, "status": "running"})

    def is_phase_done(self, job_id: str, item_key: str, phase: JobPhase) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT status FROM job_phases
                WHERE job_id = ? AND item_key = ? AND phase = ?
                """,
                (job_id, item_key, phase.value),
            ).fetchone()
        return row is not None and row["status"] == "done"

    def mark_phase_done(
        self,
        job_id: str,
        item_key: str,
        phase: JobPhase,
        detail: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO job_items(job_id, item_key, status, current_phase, retry_count, last_error, updated_at)
                VALUES (?, ?, 'in_progress', ?, 0, '', ?)
                ON CONFLICT(job_id, item_key) DO UPDATE SET
                    status = 'in_progress',
                    current_phase = excluded.current_phase,
                    updated_at = excluded.updated_at
                """,
                (job_id, item_key, phase.value, now),
            )
            conn.execute(
                """
                INSERT INTO job_phases(job_id, item_key, phase, status, detail_json, updated_at)
                VALUES (?, ?, ?, 'done', ?, ?)
                ON CONFLICT(job_id, item_key, phase) DO UPDATE SET
                    status = 'done',
                    detail_json = excluded.detail_json,
                    updated_at = excluded.updated_at
                """,
                (job_id, item_key, phase.value, json.dumps(detail or {}, ensure_ascii=False), now),
            )
        self.event_bus.publish(
            {
                "event": "job_phase_done",
                "job_id": job_id,
                "item_key": item_key,
                "phase": phase.value,
            }
        )

    def mark_item_retry_pending(self, job_id: str, item_key: str, phase: JobPhase, error: str) -> None:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO job_items(job_id, item_key, status, current_phase, retry_count, last_error, updated_at)
                VALUES (?, ?, 'retry_pending', ?, 1, ?, ?)
                ON CONFLICT(job_id, item_key) DO UPDATE SET
                    status = 'retry_pending',
                    current_phase = excluded.current_phase,
                    retry_count = job_items.retry_count + 1,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (job_id, item_key, phase.value, error[:500], now),
            )
            conn.execute(
                """
                INSERT INTO job_phases(job_id, item_key, phase, status, detail_json, updated_at)
                VALUES (?, ?, ?, 'retry_pending', ?, ?)
                ON CONFLICT(job_id, item_key, phase) DO UPDATE SET
                    status = 'retry_pending',
                    detail_json = excluded.detail_json,
                    updated_at = excluded.updated_at
                """,
                (job_id, item_key, phase.value, json.dumps({"error": error[:300]}, ensure_ascii=False), now),
            )
        self.logger.log(
            "WARN",
            "daemon.jobs",
            f"item marked retry_pending at {phase.value}",
            job_id=job_id,
            item_id=item_key,
            phase=phase.value,
            error_kind="item_retry_pending",
            detail={"error": error[:300]},
        )

    def update_progress(self, job_id: str, current: int, total: int, message: str = "") -> None:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE jobs SET progress_current = ?, progress_total = ?, updated_at = ? WHERE id = ?",
                (current, total, now, job_id),
            )
        self.event_bus.publish(
            {
                "event": "job_progress",
                "job_id": job_id,
                "current": current,
                "total": total,
                "message": message,
            }
        )

    def recover_interrupted_jobs(self) -> int:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'queued', updated_at = ? WHERE status = 'running'",
                (now,),
            )
            recovered = cur.rowcount
        if recovered:
            self.logger.log("INFO", "daemon.jobs", f"recovered {recovered} interrupted job(s)")
        return recovered

    def retry_job(self, job_id: str) -> dict[str, Any]:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'queued', error_msg = '', updated_at = ? WHERE id = ?",
                (now, job_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown job: {job_id}")
        self.event_bus.publish({"event": "job_requeued", "job_id": job_id, "status": "queued"})
        job = self.get_job(job_id)
        assert job is not None
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def run_one(self, job_row: dict[str, Any]) -> None:
        job_id = job_row["id"]
        job_type = job_row["job_type"]
        handler = self._handlers.get(job_type)
        if handler is None:
            now = _utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE jobs SET status = 'failed', error_msg = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                    (f"No handler registered for job_type={job_type}", now, now, job_id),
                )
            self.event_bus.publish({"event": "job_failed", "job_id": job_id, "status": "failed"})
            return

        self.mark_job_running(job_id)
        ctx = JobContext(self, job_id, job_type, job_row["payload"])
        try:
            result = await handler(ctx)
            now = _utc_now_iso()
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'succeeded', result_json = ?, error_msg = '', finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(result or {}, ensure_ascii=False), now, now, job_id),
                )
            self.event_bus.publish(
                {
                    "event": "job_succeeded",
                    "job_id": job_id,
                    "job_type": job_type,
                    "status": "succeeded",
                    "result": result or {},
                }
            )
        except Exception as exc:
            now = _utc_now_iso()
            err_text = str(exc)[:500]
            with self.db.connect() as conn:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed', error_msg = ?, finished_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (err_text, now, now, job_id),
                )
            self.logger.log(
                "ERROR",
                "daemon.jobs",
                f"job {job_type} failed",
                job_id=job_id,
                error_kind=type(exc).__name__,
                detail={"error": err_text},
            )
            self.event_bus.publish(
                {
                    "event": "job_failed",
                    "job_id": job_id,
                    "job_type": job_type,
                    "status": "failed",
                    "error": err_text,
                }
            )

    def _claim_next_queued_job(self) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'running', started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (now, now, row["id"]),
            )
            if cur.rowcount == 0:
                return None
            claimed = conn.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
            return self._row_to_dict(claimed) if claimed else None

    async def run_until_idle(self) -> None:
        async with self._run_lock:
            while True:
                job_row = self._claim_next_queued_job()
                if job_row is None:
                    return
                await self.run_one(job_row)

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "job_type": row["job_type"],
            "status": row["status"],
            "dedup_key": row["dedup_key"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "result": json.loads(row["result_json"] or "{}"),
            "error_msg": row["error_msg"],
            "progress_current": row["progress_current"],
            "progress_total": row["progress_total"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "updated_at": row["updated_at"],
        }
