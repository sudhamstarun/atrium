"""Embedded background scheduler tests (LOW lane + SQLite jobs table)."""

from __future__ import annotations

import asyncio

from atrium.core.registry import JobDef
from atrium.core.scheduler import JobContext


async def test_scheduler_runs_job_and_records_result(make_client) -> None:
    _, app = await make_client()

    async def sample_job(ctx: JobContext) -> dict:
        return {"echo": ctx.payload["value"], "ok": True}

    job_def = JobDef(module="test", name="echo", handler=sample_job)
    job_id = await app.state.scheduler.enqueue_job(job_def, payload={"value": 42})

    for _ in range(50):
        jobs = await app.state.scheduler.list_jobs()
        row = next((j for j in jobs if j["id"] == job_id), None)
        if row and row["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)

    assert row is not None
    assert row["status"] == "succeeded"
    assert row["priority"] == "low"
    assert row["result"] == {"echo": 42, "ok": True}
    assert row["started_at"] is not None
    assert row["finished_at"] is not None


async def test_scheduler_records_job_failure(make_client) -> None:
    _, app = await make_client()

    async def failing_job(_ctx: JobContext) -> dict:
        raise RuntimeError("boom")

    job_def = JobDef(module="test", name="fail", handler=failing_job)
    job_id = await app.state.scheduler.enqueue_job(job_def)

    for _ in range(50):
        jobs = await app.state.scheduler.list_jobs()
        row = next((j for j in jobs if j["id"] == job_id), None)
        if row and row["status"] == "failed":
            break
        await asyncio.sleep(0.01)

    assert row is not None
    assert row["status"] == "failed"
    assert "boom" in (row["error"] or "")
