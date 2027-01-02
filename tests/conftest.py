"""Shared pytest fixtures and mocked Ollama SSE helpers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from atrium.config import Settings
from atrium.main import create_app

TEST_TOKEN = "atr_test_secret_token_12345"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}


def make_sse_bytes(chunks: list[dict[str, Any]], include_done: bool = True) -> bytes:
    """Encode OpenAI-compatible chat completion chunks as SSE bytes."""
    lines: list[str] = []
    for chunk in chunks:
        lines.append(f"data: {json.dumps(chunk)}\n\n")
    if include_done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def parse_sse_events(body_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse an SSE response body into a list of (event_name, json_data) tuples."""
    events: list[tuple[str, dict[str, Any]]] = []
    normalized = body_text.replace("\r\n", "\n")
    for frame in normalized.split("\n\n"):
        if not frame.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "db_path": tmp_path / "atrium_test.db",
        "secrets_backend": "env",
        "api_token": TEST_TOKEN,
        "keyring_enabled": False,
        "admin_email": "admin@example.com",
        "admin_display_name": "Admin",
        "llm_provider": "auto",
        "llm_base_url": None,
        "llm_api_key": None,
        "llm_timeout_seconds": None,
        "llm_max_concurrency": 1,
        "llm_lifecycle": "auto",
        "ollama_url": "http://127.0.0.1:11434",
        "model": "qwen4:latest",
        "fast_model": "gemma4:e4b",
        "fast_model_think": False,
        "scheduler_enabled": False,
        "mcp_enabled": True,
        "mail_enabled": True,
        "mail_layout": "atrium",
        "mail_draft_folder_name": "Atrium/Draft",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def make_ollama_transport(
    *,
    reachable: bool = True,
    loaded_models: list[dict[str, Any]] | None = None,
    available_models: list[dict[str, Any]] | None = None,
    chat_handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> httpx.MockTransport:
    """Create an httpx.MockTransport emulating local Ollama endpoints."""
    ps_models = (
        loaded_models
        if loaded_models is not None
        else [{"name": "qwen4:latest", "size_vram": 25_000_000_000, "size": 25_000_000_000}]
    )
    tag_models = (
        available_models
        if available_models is not None
        else [{"name": "qwen4:latest"}]
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if not reachable:
            raise httpx.ConnectError("Connection refused", request=request)
        path = request.url.path
        if path == "/api/ps":
            return httpx.Response(200, json={"models": ps_models})
        if path == "/api/tags":
            return httpx.Response(200, json={"models": tag_models})
        if path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": m.get("name") or m.get("model"), "object": "model"}
                        for m in tag_models
                    ],
                },
            )
        if path == "/v1/chat/completions" and chat_handler is not None:
            return chat_handler(request)
        if path == "/api/chat" and chat_handler is not None:
            resp = chat_handler(request)
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" in ctype or resp.content.startswith(b"data:"):
                # Auto-adapt SSE chat_handler mocks to Ollama native /api/chat JSON.
                parts: list[str] = []
                for line in resp.content.decode("utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if not s.startswith("data:"):
                        continue
                    data_str = s[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk, dict):
                        for ch in chunk.get("choices") or []:
                            delta = ch.get("delta") or {}
                            if delta.get("content"):
                                parts.append(str(delta["content"]))
                return httpx.Response(
                    resp.status_code,
                    json={"message": {"role": "assistant", "content": "".join(parts)}, "done": True},
                )
            return resp
        return httpx.Response(404, json={"error": f"Unhandled mock path: {path}"})

    return httpx.MockTransport(handler)


def make_openai_transport(
    *,
    reachable: bool = True,
    models: list[dict[str, Any]] | None = None,
    expected_api_key: str | None = None,
    chat_handler: Callable[[httpx.Request], httpx.Response] | None = None,
) -> httpx.MockTransport:
    """Create an httpx.MockTransport emulating Splash / OpenAI-only `/v1` endpoints."""
    model_rows = (
        models
        if models is not None
        else [{"id": "Qwen4-35B-A3B", "object": "model"}]
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if not reachable:
            raise httpx.ConnectError("Connection refused", request=request)
        if expected_api_key:
            auth = request.headers.get("authorization", "")
            if auth != f"Bearer {expected_api_key}":
                return httpx.Response(401, json={"error": "unauthorized"})
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": model_rows})
        if path == "/v1/chat/completions" and chat_handler is not None:
            return chat_handler(request)
        # Explicitly return 404 on Ollama-only endpoints.
        if path in ("/api/ps", "/api/tags", "/api/chat"):
            return httpx.Response(404, json={"error": f"Not supported: {path}"})
        return httpx.Response(404, json={"error": f"Unhandled mock path: {path}"})

    return httpx.MockTransport(handler)


@pytest.fixture
async def make_client(tmp_path: Path):
    """Factory fixture yielding (async_client, app) with full FastAPI lifespan active."""
    cleanups: list[Callable[[], Any]] = []

    async def _create(
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        extra_modules: list[Any] | None = None,
        secret_store: Any | None = None,
        mail_provider_factory: Any | None = None,
        task_provider_factory: Any | None = None,
    ) -> tuple[httpx.AsyncClient, Any]:
        cfg = settings or make_settings(tmp_path)
        mock_transport = transport or make_ollama_transport()
        app = create_app(
            cfg,
            extra_modules=extra_modules,
            llm_transport=mock_transport,
            secret_store=secret_store,
            mail_provider_factory=mail_provider_factory,
            task_provider_factory=task_provider_factory,
        )
        # Run lifespan enter & exit inside one dedicated task so anyio TaskGroup
        # cancel scopes (used by MCP StreamableHTTPSessionManager) unwind cleanly.
        ready = asyncio.Event()
        stop = asyncio.Event()
        startup_error: list[BaseException] = []

        async def _run_lifespan() -> None:
            try:
                async with app.router.lifespan_context(app):
                    ready.set()
                    await stop.wait()
            except BaseException as exc:
                if not ready.is_set():
                    startup_error.append(exc)
                    ready.set()
                else:
                    raise

        lifespan_task = asyncio.create_task(_run_lifespan())
        await ready.wait()
        if startup_error:
            raise startup_error[0]

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )

        async def _cleanup() -> None:
            await client.aclose()
            stop.set()
            await lifespan_task

        cleanups.append(_cleanup)
        return client, app

    yield _create

    for cleanup in reversed(cleanups):
        await cleanup()
