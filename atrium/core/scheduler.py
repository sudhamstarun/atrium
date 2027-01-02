"""Lightweight embedded background job runner dispatching to the LOW GPU lane."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from atrium.config import Settings
from atrium.core.approvals import record_audit
from atrium.core.auth import ADMIN_USER_ID, get_current_principal
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.llm import LLMClient, Priority, StreamResult
from atrium.core.registry import JobDef, ModuleRegistry

logger = logging.getLogger(__name__)


class JobAlreadyRunningError(RuntimeError):
    """Raised when attempting to start a job that already has an active flight."""


def _deserialize_job_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    for col, key in (("payload_json", "payload"), ("result_json", "result")):
        raw = item.pop(col, None)
        try:
            item[key] = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            item[key] = raw
    return item


@dataclass
class JobContext:
    """Context injected into background job handlers."""

    job_id: str
    db: Database
    llm: LLMClient
    registry: ModuleRegistry
    settings: Settings
    payload: dict[str, Any]
    fast_llm: LLMClient | None = None

    async def complete_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        response_format: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> StreamResult:
        """Run an LLM completion pinned strictly to the LOW-priority lane."""
        return await self.llm.complete_chat(
            model=model or self.settings.model,
            messages=messages,
            tools=tools,
            priority=Priority.LOW,
            temperature=temperature,
            response_format=response_format,
            think=think,
        )

    async def complete_json(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        think: bool | None = None,
        num_ctx: int | None = None,
        num_predict: int | None = None,
    ) -> StreamResult:
        """Run a fast structured-JSON completion on the LOW GPU lane.

        Uses Ollama `/api/chat` when connected to Ollama, and OpenAI
        `/v1/chat/completions` (`response_format=json_object`) otherwise.
        """
        effective_model = model or self.settings.fast_model
        effective_think = self.settings.fast_model_think if think is None else think
        effective_num_ctx = self.settings.fast_model_num_ctx if num_ctx is None else num_ctx
        # Route default/fast-model calls to fast_llm; explicit escalation models stay on primary llm.
        target_llm = (
            self.fast_llm
            if self.fast_llm is not None and effective_model == self.settings.fast_model
            else self.llm
        )
        return await target_llm.complete_json(
            model=effective_model,
            messages=messages,
            priority=Priority.LOW,
            temperature=temperature,
            think=effective_think,
            num_ctx=effective_num_ctx,
            num_predict=num_predict,
        )

    async def report_progress(self, data: dict[str, Any]) -> None:
        """Persist live progress JSON on a running job row (visible in Jobs & Mail Ops)."""
        await self.db.execute(
            "UPDATE jobs SET result_json = ? WHERE id = ? AND status = 'running'",
            (json.dumps(data), self.job_id),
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
        fast_llm: LLMClient | None = None,
    ) -> None:
        self.db = db
        self.llm = llm
        self.fast_llm = fast_llm
        self.registry = registry
        self.settings = settings
        self._loop_tasks: list[asyncio.Task[None]] = []
        self._job_tasks: set[asyncio.Task[None]] = set()
        self._tasks_by_id: dict[str, asyncio.Task[None]] = {}
        self._running_jobs: set[str] = set()
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        self._stop_event.clear()
        # Sweep stale queued/running rows left behind by an unclean shutdown/restart.
        await self.db.execute(
            """
            UPDATE jobs
            SET status = 'cancelled', error = COALESCE(error, 'Interrupted by server restart'), finished_at = ?
            WHERE status IN ('queued', 'running')
            """,
            (utc_now_iso(),),
        )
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
        self._tasks_by_id.clear()
        self._running_jobs.clear()

    def get_job_def(self, full_name: str) -> JobDef | None:
        """Look up a registered JobDef by its qualified `module.name`."""
        return self.registry.get_job(full_name)

    def is_job_running(self, full_name: str) -> bool:
        prefix = f"{full_name}:"
        return any(k == full_name or k.startswith(prefix) for k in self._running_jobs)

    def _flight_key(self, full_name: str, payload: dict[str, Any]) -> str:
        target_user = payload.get("user_id")
        if isinstance(target_user, str) and target_user.strip():
            return f"{full_name}:{target_user.strip()}"
        return full_name

    def _has_flight_conflict(self, full_name: str, flight_key: str) -> bool:
        if flight_key == full_name:
            return self.is_job_running(full_name)
        return full_name in self._running_jobs or flight_key in self._running_jobs

    def list_registered_jobs(self) -> list[dict[str, Any]]:
        return [
            {
                "full_name": jd.full_name,
                "module": jd.module,
                "name": jd.name,
                "description": jd.description,
                "interval_seconds": jd.interval_seconds,
                "run_on_startup": jd.run_on_startup,
                "default_payload": jd.default_payload,
                "running": self.is_job_running(jd.full_name),
            }
            for jd in self.registry.all_jobs()
        ]

    async def _run_periodic(self, job_def: JobDef) -> None:
        assert job_def.interval_seconds is not None
        if job_def.run_on_startup:
            await self._try_enqueue_periodic(job_def)
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=job_def.interval_seconds,
                )
                break
            except TimeoutError:
                await self._try_enqueue_periodic(job_def)

    async def _try_enqueue_periodic(self, job_def: JobDef) -> None:
        try:
            await self.enqueue_job(job_def, payload=job_def.default_payload)
        except JobAlreadyRunningError:
            logger.info("Skipping periodic run of %s: previous run still active.", job_def.full_name)

    async def enqueue_job(
        self,
        job_def: JobDef,
        *,
        payload: dict[str, Any] | None = None,
        priority: Priority = Priority.LOW,
        user_id: str | None = None,
    ) -> str:
        """Persist a queued job row and schedule execution with single-flight overlap guard."""
        job_payload = payload if payload is not None else dict(job_def.default_payload)
        flight_key = self._flight_key(job_def.full_name, job_payload)
        if self._has_flight_conflict(job_def.full_name, flight_key):
            raise JobAlreadyRunningError(f"Job '{job_def.full_name}' is already running.")

        principal = get_current_principal()
        owner_id = user_id or (principal.user_id if principal is not None else ADMIN_USER_ID)
        self._running_jobs.add(flight_key)
        job_id = new_id()
        now = utc_now_iso()
        priority_label = "high" if priority == Priority.HIGH else "low"

        try:
            await self.db.execute(
                """
                INSERT INTO jobs (id, user_id, module, name, status, priority, payload_json, created_at)
                VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
                """,
                (job_id, owner_id, job_def.module, job_def.name, priority_label, json.dumps(job_payload), now),
            )
        except BaseException:
            self._running_jobs.discard(flight_key)
            raise

        task = asyncio.create_task(
            self._execute_job(job_id, job_def, job_payload, owner_id=owner_id, flight_key=flight_key),
            name=f"atrium-job:{job_def.full_name}:{job_id[:8]}",
        )
        self._job_tasks.add(task)
        self._tasks_by_id[job_id] = task

        def _cleanup(done_task: asyncio.Task[None], jid: str = job_id) -> None:
            self._job_tasks.discard(done_task)
            self._tasks_by_id.pop(jid, None)

        task.add_done_callback(_cleanup)
        return job_id

    async def cancel_job(self, job_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
        """Request cooperative cancellation of a queued/running job (preserving partial result_json)."""
        run = await self.get_job_run(job_id, user_id=user_id)
        if run is None:
            return None
        if run["status"] not in ("queued", "running"):
            return run
        task = self._tasks_by_id.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, TimeoutError):
                pass
        else:
            await self.db.execute(
                "UPDATE jobs SET status = 'cancelled', finished_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                (utc_now_iso(), job_id),
            )
        return await self.get_job_run(job_id, user_id=user_id)

    async def _execute_job(
        self,
        job_id: str,
        job_def: JobDef,
        payload: dict[str, Any],
        *,
        owner_id: str = ADMIN_USER_ID,
        flight_key: str | None = None,
    ) -> None:
        active_key = flight_key or job_def.full_name
        try:
            started_at = utc_now_iso()
            await self.db.execute(
                "UPDATE jobs SET status = 'running', started_at = ? WHERE id = ?",
                (started_at, job_id),
            )
            ctx = JobContext(
                job_id=job_id,
                db=self.db,
                llm=self.llm,
                fast_llm=self.fast_llm,
                registry=self.registry,
                settings=self.settings,
                payload=payload,
            )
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
                user_id=owner_id,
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
                user_id=owner_id,
                actor=f"scheduler:{job_id}",
                module=job_def.module,
                action="job.failed",
                target_type="job",
                target_id=job_id,
                status="error",
                detail={"job": job_def.full_name, "error": str(exc)},
            )
        finally:
            self._running_jobs.discard(active_key)

    async def get_job_run(self, job_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
        if user_id is not None:
            row = await self.db.fetchone(
                "SELECT * FROM jobs WHERE id = ? AND user_id = ?",
                (job_id, user_id),
            )
        else:
            row = await self.db.fetchone("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return _deserialize_job_row(row) if row is not None else None

    async def list_jobs(self, limit: int = 50, *, user_id: str | None = None) -> list[dict[str, Any]]:
        if user_id is not None:
            rows = await self.db.fetchall(
                "SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return [_deserialize_job_row(row) for row in rows]
