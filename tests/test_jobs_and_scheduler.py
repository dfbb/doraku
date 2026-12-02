from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from doraku.daemon.jobs import JobContext, JobEventBus, JobPhase, JobRunner
from doraku.daemon.scheduler import DaemonScheduler
from doraku.observability.logger import StructuredLogger
from doraku.storage.db import Database


@pytest.mark.asyncio
async def test_job_recovery_resumes_from_last_completed_phase(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    bus = JobEventBus()
    runner = JobRunner(db, StructuredLogger(tmp_path / "logs", mirror_stdout=False), bus)
    executed: list[str] = []

    job_id = runner.enqueue("ingest_item", {"item_id": "it_1"})
    runner.mark_job_running(job_id)
    runner.mark_phase_done(job_id, "it_1", JobPhase.DISCOVERED)
    runner.mark_phase_done(job_id, "it_1", JobPhase.FETCHED)

    async def handler(ctx: JobContext) -> dict:
        for phase in (JobPhase.DISCOVERED, JobPhase.FETCHED, JobPhase.CONVERTED, JobPhase.RATED):
            if not ctx.is_phase_done("it_1", phase):
                executed.append(phase.value)
                ctx.mark_phase_done("it_1", phase)
        return {"ok": True}

    runner.register_handler("ingest_item", handler)
    assert runner.recover_interrupted_jobs() == 1
    await runner.run_until_idle()
    assert executed == ["converted", "rated"]
    job = runner.get_job(job_id)
    assert job is not None and job["status"] == "succeeded"


@pytest.mark.asyncio
async def test_job_dedup_item_retry_pending_and_event_bus(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    bus = JobEventBus()
    runner = JobRunner(db, StructuredLogger(tmp_path / "logs", mirror_stdout=False), bus)

    j1 = runner.enqueue("sync_rss", {"source_id": "src_1"}, dedup_key="rss:src_1")
    j2 = runner.enqueue("sync_rss", {"source_id": "src_1"}, dedup_key="rss:src_1")
    assert j1 == j2

    seen_events: list[dict] = []

    async def collector():
        async for ev in bus.subscribe():
            seen_events.append(ev)
            if ev.get("status") == "succeeded":
                break

    sub_task = asyncio.create_task(collector())
    await asyncio.sleep(0.01)

    async def batch_handler(ctx: JobContext) -> dict:
        ctx.mark_item_retry_pending("bad_item", JobPhase.FETCHED, "HTTP 429 rate limited")
        ctx.mark_phase_done("good_item", JobPhase.FETCHED)
        ctx.update_progress(1, 2)
        return {"ok": 1, "retry_pending": 1}

    runner.register_handler("sync_rss", batch_handler)
    await runner.run_until_idle()
    await asyncio.wait_for(sub_task, timeout=2.0)

    assert any(ev.get("job_id") == j1 and ev.get("status") == "succeeded" for ev in seen_events)
    with db.connect() as conn:
        bad = conn.execute(
            "SELECT status, retry_count, last_error FROM job_items WHERE job_id = ? AND item_key = 'bad_item'",
            (j1,),
        ).fetchone()
    assert bad["status"] == "retry_pending"
    assert bad["retry_count"] == 1
    assert "429" in bad["last_error"]


def test_scheduler_catches_up_after_sleep_and_dedups_same_source(tmp_path: Path):
    db = Database(tmp_path / "doraku.db")
    db.init_schema()
    runner = JobRunner(db, StructuredLogger(tmp_path / "logs", mirror_stdout=False), JobEventBus())
    sched = DaemonScheduler(db, runner, timezone_name="Asia/Shanghai", daily_hour=8, daily_minute=0)
    sched.seed_schedule("daily_rss", next_run_at="2026-12-01T00:00:00+00:00")
    now = datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)
    first = sched.check_due_schedules(now=now)
    second = sched.check_due_schedules(now=now)
    assert len(first) == 1 and second == []
