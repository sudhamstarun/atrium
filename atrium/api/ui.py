"""Installable Control-Plane PWA shell, manifest, and service worker routes."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

router = APIRouter(tags=["ui"])
STATIC_DIR = Path(__file__).parent.parent / "static"
UI_FILE = STATIC_DIR / "ui.html"
MANIFEST_FILE = STATIC_DIR / "manifest.json"
SW_FILE = STATIC_DIR / "sw.js"


@router.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/ui")


@router.get("/ui", response_class=HTMLResponse)
async def control_plane_ui() -> HTMLResponse:
    return HTMLResponse(
        content=UI_FILE.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/manifest.json", include_in_schema=False)
async def web_manifest() -> FileResponse:
    return FileResponse(
        path=MANIFEST_FILE,
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/sw.js", include_in_schema=False)
async def service_worker() -> Response:
    return Response(
        content=SW_FILE.read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )
