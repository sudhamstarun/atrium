"""FastAPI application factory and lifespan orchestration."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from atrium import __version__
from atrium.api import approvals, chat, conversations, health, tools, ui
from atrium.config import Settings
from atrium.core.db import Database
from atrium.core.llm import LLMClient
from atrium.core.registry import AtriumModule, ModuleRegistry
from atrium.core.scheduler import Scheduler
from atrium.core.security import BearerAuthMiddleware, load_secret
from atrium.modules.system import SystemModule

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    extra_modules: list[AtriumModule] | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Construct the Atrium FastAPI app with optional test overrides."""
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        started_at = time.monotonic()
        db = Database(cfg.db_path)
        await db.connect()

        llm = LLMClient(
            base_url=cfg.ollama_url,
            timeout_seconds=cfg.ollama_timeout_seconds,
            transport=llm_transport,
        )
        await llm.start()

        api_token = load_secret(
            cfg.keyring_username,
            service=cfg.keyring_service,
            env_fallback=cfg.api_token,
            keyring_enabled=cfg.keyring_enabled,
        )
        if not api_token:
            logger.warning(
                "No Atrium API token found in Keychain (service=%r) or ATRIUM_API_TOKEN. "
                "/v1/* routes will fail closed with HTTP 503 until configured.",
                cfg.keyring_service,
            )

        registry = ModuleRegistry()
        registry.register(SystemModule(llm=llm, started_at_monotonic=started_at))
        for module in extra_modules or []:
            registry.register(module)
        registry.mount_routers(app)

        scheduler = Scheduler(db=db, llm=llm, registry=registry, settings=cfg)

        app.state.settings = cfg
        app.state.started_at_monotonic = started_at
        app.state.db = db
        app.state.llm = llm
        app.state.registry = registry
        app.state.scheduler = scheduler
        app.state.api_token = api_token

        if cfg.scheduler_enabled:
            await scheduler.start()

        try:
            yield
        finally:
            await scheduler.stop()
            await llm.close()
            await db.close()

    app = FastAPI(
        title="Atrium",
        version=__version__,
        description="Private, local-first personal AI home hub (Phase 1 shared baseline).",
        lifespan=lifespan,
    )
    app.add_middleware(BearerAuthMiddleware, protected_prefix="/v1")

    app.include_router(health.router)
    app.include_router(chat.router)
    app.include_router(conversations.router)
    app.include_router(tools.router)
    app.include_router(approvals.router)
    app.include_router(ui.router)

    return app


app = create_app()
