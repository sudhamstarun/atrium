"""Minimal single-file mobile-friendly smoke-test UI route."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter(tags=["ui"])
UI_FILE = Path(__file__).parent.parent / "static" / "ui.html"


@router.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/ui")


@router.get("/ui", response_class=HTMLResponse)
async def smoke_test_ui() -> HTMLResponse:
    return HTMLResponse(content=UI_FILE.read_text(encoding="utf-8"))
