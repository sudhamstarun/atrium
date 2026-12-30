"""Lightweight embedded background job runner dispatching to the LOW GPU lane."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from atrium.config import Settings
from atrium.core.approvals import record_audit
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.llm import LLMClient, Priority, StreamResult
from atrium.core.registry import JobDef, ModuleRegistry

logger = logging.getLogger(__name__)


@dataclass
class JobContext:
    """Context injected into background job handlers."""

    job_id: str
    db: Database
    llm: LLMClient
    registry: ModuleRegistry
    settings: Settings
    payload: dict[str, Any]

    async def complete_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> StreamResult:
        """Run an LLM completion pinned strictly to the LOW-priority lane."""
        return await self.llm.complete_chat(
            model=model or self.settings.model,
            messages=messages,
            tools=tools,
            priority=Priority.LOW,
        )


class Scheduler:
    """Runs registered periodic and ad-hoc jobs, logging state transitions to SQLite `jobs`."""

    def __init__(
        self,
        *,
        db: Database,
        llm: LLMClient,
        registry: ModuleRegistry,
        settings: Settings,
    ) -> None:
        self.db = db
        self.llm = llm
        self.registry = registry
        self.settings = settings
        self._loop_tasks: list[asyncio.Task[None]] = []
        self._job_tasks: set[asyncio.Task[None]] = set()
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        self._stop_event.clear()
        for job_def in self.registry.all_jobs():
            if job_def.interval_seconds is not None and job_def.interval_seconds > 0:
                task = asyncio.create_task(
                    self._run_periodic(job_def),
                    name=f"atrium-sched:{job_def.full_name}",
                )
                self._loop_tasks.append(task)
            elif job_def.run_on_startup:
                await self.enqueue_job(job_def, payload=job_def.default_payload)

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._loop_tasks:
            task.cancel()
        for task in list(self._job_tasks):
            task.cancel()
        await asyncio.gather(*self._loop_tasks, *self._job_tasks, return_exceptions=True)
        self._loop_tasks.clear()
        self._job_tasks.clear()

    async def _run_periodic(self, job_def: JobDef) -> None:
        assert job_def.interval_seconds is not None
        if job_def.run_on_startup:
            await self.enqueue_job(job_def, payload=job_def.default_payload)
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=job_def.interval_seconds,
                )
                break
            except TimeoutError:
                await self.enqueue_job(job_def, payload=job_def.default_payload)

    async def enqueue_job(
        self,
        job_def: JobDef,
        *,
        payload: dict[str, Any] | None = None,
        priority: Priority = Priority.LOW,
    ) -> str:
        """Persist a queued job row and schedule its execution."""
        job_id = new_id()
        now = utc_now_iso()
        job_payload = payload if payload is not None else dict(job_def.default_payload)
        priority_label = "high" if priority == Priority.HIGH else "low"

        await self.db.execute(
            """
            INSERT INTO jobs (id, module, name, status, priority, payload_json, created_at)
            VALUES (?, ?, ?, 'queued', ?, ?, ?)
            """,
            (job_id, job_def.module, job_def.name, priority_label, json.dumps(job_payload), now),
        )

        task = asyncio.create_task(
            self._execute_job(job_id, job_def, job_payload),
            name=f"atrium-job:{job_def.full_name}:{job_id[:8]}",
        )
        self._job_tasks.add(task)
        task.add_done_callback(self._job_tasks.discard)
        return job_id

    async def _execute_job(
        self,
        job_id: str,
        job_def: JobDef,
        payload: dict[str, Any],
    ) -> None:
        started_at = utc_now_iso()
        await self.db.execute(
            "UPDATE jobs SET status = 'running', started_at = ? WHERE id = ?",
            (started_at, job_id),
        )
        ctx = JobContext(
            job_id=job_id,
            db=self.db,
            llm=self.llm,
            registry=self.registry,
            settings=self.settings,
            payload=payload,
        )
        try:
            result = await job_def.handler(ctx)
            finished_at = utc_now_iso()
            await self.db.execute(
                """
                UPDATE jobs
                SET status = 'succeeded', result_json = ?, finished_at = ?
                WHERE id = ?
                """,
                (json.dumps(result) if result is not None else None, finished_at, job_id),
            )
            await record_audit(
                self.db,
                actor=f"scheduler:{job_id}",
                module=job_def.module,
                action="job.succeeded",
                target_type="job",
                target_id=job_id,
                status="ok",
                detail={"job": job_def.full_name},
            )
        except asyncio.CancelledError:
            await self.db.execute(
                "UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE id = ?",
                (utc_now_iso(), job_id),
            )
            raise
        except Exception as exc:
            logger.exception("Background job %s (%s) failed", job_def.full_name, job_id)
            await self.db.execute(
                "UPDATE jobs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                (str(exc), utc_now_iso(), job_id),
            )
            await record_audit(
                self.db,
                actor=f"scheduler:{job_id}",
                module=job_def.module,
                action="job.failed",
                target_type="job",
                target_id=job_id,
                status="error",
                detail={"job": job_def.full_name, "error": str(exc)},
            )

    async def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for col, key in (("payload_json", "payload"), ("result_json", "result")):
                raw = item.pop(col, None)
                try:
                    item[key] = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    item[key] = raw
            out.append(item)
        return out
