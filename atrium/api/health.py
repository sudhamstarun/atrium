"""Health endpoint with minimal public liveness and auth-gated diagnostics."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Request

from atrium.core.system_info import get_host_summary

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    llm = request.app.state.llm
    started_at: float = request.app.state.started_at_monotonic
    uptime_seconds = round(time.monotonic() - started_at, 2)

    probe = await llm.health_probe()
    status = "ok" if probe["reachable"] else "degraded"

    payload: dict[str, Any] = {
        "status": status,
        "uptime_seconds": uptime_seconds,
        "llm_reachable": probe["reachable"],
        # Backward-compatible alias for existing clients.
        "ollama_reachable": probe["reachable"],
    }

    if getattr(request.state, "authenticated", False):
        principal = getattr(request.state, "principal", None)
        payload["authenticated"] = True
        payload["auth_method"] = getattr(request.state, "auth_method", "bearer")
        auth_user = getattr(request.state, "auth_user", None)
        if auth_user:
            payload["auth_user"] = auth_user
        if principal is not None:
            payload["role"] = principal.role
        # Detailed host/GPU diagnostics are strictly admin-only.
        if principal is None or principal.is_admin:
            registry = request.app.state.registry
            payload["llm"] = probe
            payload["ollama"] = probe
            payload["loaded_models"] = probe["loaded_models"]
            payload["queue_depth"] = llm.queue_status()
            payload["host"] = get_host_summary(started_at)
            payload["modules"] = [m["name"] for m in registry.list_modules()]

    return payload
