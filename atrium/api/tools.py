"""Tool & module discovery endpoint."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

router = APIRouter(prefix="/v1/tools", tags=["tools"])


@router.get("")
async def list_tools(request: Request) -> dict[str, Any]:
    registry = request.app.state.registry
    return {
        "modules": registry.list_modules(),
        "tools": registry.list_tools(),
    }
