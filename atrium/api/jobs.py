"""Background job discovery, run history, and manual trigger endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from atrium.core.auth import AuthForbiddenError, AuthPrincipal, require_principal, require_scope
from atrium.core.scheduler import JobAlreadyRunningError, Scheduler

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


def _req_jobs_scope() -> AuthPrincipal:
    principal = require_principal()
    try:
        return require_scope("jobs", principal)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


class RunJobRequest(BaseModel):
    payload: dict[str, Any] | None = None


@router.get("")
async def list_registered_jobs(request: Request) -> dict[str, Any]:
    _req_jobs_scope()
    scheduler: Scheduler = request.app.state.scheduler
    return {"jobs": scheduler.list_registered_jobs()}


@router.get("/runs")
async def list_job_runs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    principal = _req_jobs_scope()
    scheduler: Scheduler = request.app.state.scheduler
    runs = await scheduler.list_jobs(
        limit=limit,
        user_id=None if principal.is_admin else principal.user_id,
    )
    return {"runs": runs}


@router.get("/runs/{job_id}")
async def get_job_run(request: Request, job_id: str) -> dict[str, Any]:
    principal = _req_jobs_scope()
    scheduler: Scheduler = request.app.state.scheduler
    run = await scheduler.get_job_run(
        job_id,
        user_id=None if principal.is_admin else principal.user_id,
    )
    if run is None:
        raise HTTPException(status_code=404, detail=f"Job run {job_id!r} not found.")
    return {"run": run}


@router.post("/runs/{job_id}/cancel")
async def cancel_job_run(request: Request, job_id: str) -> dict[str, Any]:
    principal = _req_jobs_scope()
    scheduler: Scheduler = request.app.state.scheduler
    run = await scheduler.cancel_job(
        job_id,
        user_id=None if principal.is_admin else principal.user_id,
    )
    if run is None:
        raise HTTPException(status_code=404, detail=f"Job run {job_id!r} not found.")
    return {"run": run}


@router.post("/{full_name}/run", status_code=202)
async def trigger_job(
    request: Request,
    full_name: str,
    body: RunJobRequest | None = None,
) -> dict[str, Any]:
    principal = _req_jobs_scope()
    scheduler: Scheduler = request.app.state.scheduler
    job_def = scheduler.get_job_def(full_name)
    if job_def is None:
        raise HTTPException(status_code=404, detail=f"Job {full_name!r} not found.")

    if principal.is_admin:
        payload = dict(body.payload) if (body is not None and body.payload is not None) else None
    else:
        # Never let a non-admin omit or spoof user_id in job payloads.
        payload = dict(body.payload) if (body is not None and body.payload is not None) else {}
        payload["user_id"] = principal.user_id
    try:
        job_id = await scheduler.enqueue_job(job_def, payload=payload, user_id=principal.user_id)
    except JobAlreadyRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        "job_id": job_id,
        "full_name": job_def.full_name,
        "status": "queued",
    }
