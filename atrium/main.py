"""FastAPI application factory and lifespan orchestration."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

from atrium import __version__
from atrium.api import approvals, audit, auth, chat, conversations, health, jobs, tools, ui
from atrium.config import Settings
from atrium.core.auth import require_principal, sync_admin_user_from_settings
from atrium.core.db import Database
from atrium.core.llm import LLMClient
from atrium.core.registry import AtriumModule, ModuleRegistry, ResourceDef
from atrium.core.scheduler import Scheduler
from atrium.core.secrets import SecretStore, build_secret_store
from atrium.core.security import AuthMiddleware, load_api_token
from atrium.mcp.server import build_mcp_http_app
from atrium.modules.mail.module import MailModule, ProviderFactory
from atrium.modules.system import SystemModule
from atrium.modules.tasks.module import TaskProviderFactory, TasksModule

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    extra_modules: list[AtriumModule] | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
    secret_store: SecretStore | None = None,
    mail_provider_factory: ProviderFactory | None = None,
    task_provider_factory: TaskProviderFactory | None = None,
) -> FastAPI:
    """Construct the Atrium FastAPI app with optional test overrides."""
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        started_at = time.monotonic()
        db = Database(cfg.db_path)
        await db.connect()
        await sync_admin_user_from_settings(db, cfg)

        secrets = secret_store or build_secret_store(cfg)

        llm = LLMClient(
            base_url=cfg.effective_llm_base_url,
            timeout_seconds=cfg.effective_llm_timeout_seconds,
            api_key=cfg.llm_api_key,
            provider=cfg.effective_llm_provider,
            max_concurrency=cfg.llm_max_concurrency,
            transport=llm_transport,
        )
        await llm.start()

        fast_llm = llm
        if cfg.has_separate_fast_llm:
            fast_llm = LLMClient(
                base_url=cfg.effective_fast_llm_base_url,
                timeout_seconds=cfg.effective_llm_timeout_seconds,
                api_key=cfg.fast_llm_api_key if cfg.fast_llm_api_key is not None else cfg.llm_api_key,
                provider=cfg.effective_fast_llm_provider,
                max_concurrency=cfg.llm_max_concurrency,
                transport=llm_transport,
            )
            await fast_llm.start()

        api_token = await load_api_token(secrets, cfg)
        if not api_token:
            logger.warning(
                "No Atrium API token found at %r or ATRIUM_API_TOKEN. "
                "/v1/* and /mcp routes will fail closed with HTTP 503 until configured.",
                cfg.op_api_token_ref,
            )

        registry = ModuleRegistry()
        scheduler_ref: list[Scheduler | None] = [None]

        registry.register(SystemModule(llm=llm, started_at_monotonic=started_at))
        if cfg.mail_enabled:
            registry.register(
                MailModule(
                    db=db,
                    secret_store=secrets,
                    settings=cfg,
                    scheduler_getter=lambda: scheduler_ref[0],
                    llm_getter=lambda: llm,
                    fast_llm_getter=lambda: fast_llm,
                    provider_factory=mail_provider_factory,
                )
            )
        if cfg.tasks_enabled:
            registry.register(
                TasksModule(
                    db=db,
                    secret_store=secrets,
                    settings=cfg,
                    scheduler_getter=lambda: scheduler_ref[0],
                    provider_factory=task_provider_factory,
                )
            )
        for module in extra_modules or []:
            registry.register(module)
        registry.mount_routers(app)

        scheduler = Scheduler(db=db, llm=llm, fast_llm=fast_llm, registry=registry, settings=cfg)
        scheduler_ref[0] = scheduler

        registry.register_resource(
            ResourceDef(
                uri="atrium://jobs/recent",
                name="Recent Jobs",
                description="Recent background job runs and currently registered jobs.",
                handler=lambda: _jobs_recent_snapshot(scheduler),
            )
        )

        app.state.settings = cfg
        app.state.started_at_monotonic = started_at
        app.state.db = db
        app.state.secrets = secrets
        app.state.llm = llm
        app.state.fast_llm = fast_llm
        app.state.registry = registry
        app.state.scheduler = scheduler
        app.state.api_token = api_token

        session_manager = None
        if cfg.mcp_enabled:
            session_manager, mcp_asgi_app = build_mcp_http_app(registry=registry, db=db)
            app.router.routes = [
                r for r in app.router.routes if getattr(r, "path", None) not in {"/mcp", "/mcp/"}
            ]
            app.router.routes.append(Route("/mcp", endpoint=mcp_asgi_app))
            app.router.routes.append(Route("/mcp/", endpoint=mcp_asgi_app))

        if cfg.scheduler_enabled:
            await scheduler.start()

        try:
            if session_manager is not None:
                async with session_manager.run():
                    yield
            else:
                yield
        finally:
            await scheduler.stop()
            if fast_llm is not llm:
                await fast_llm.close()
            await llm.close()
            await db.close()

    app = FastAPI(
        title="Atrium",
        version=__version__,
        description="Private, local-first personal AI home hub (Phase 2 agent-ready backend).",
        lifespan=lifespan,
    )
    app.add_middleware(
        AuthMiddleware,
        protected_prefixes=("/v1", "/mcp"),
        tailscale_auth_enabled=cfg.tailscale_auth_enabled,
        tailscale_allowed_logins=cfg.tailscale_allowed_logins,
        session_cookie_name=cfg.session_cookie_name,
        webauthn_origins=cfg.webauthn_origins,
    )
    app.mount("/static", StaticFiles(directory=str(ui.STATIC_DIR)), name="static")

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(chat.router)
    app.include_router(conversations.router)
    app.include_router(tools.router)
    app.include_router(approvals.router)
    app.include_router(jobs.router)
    app.include_router(audit.router)
    app.include_router(ui.router)

    return app


async def _jobs_recent_snapshot(scheduler: Scheduler) -> dict:
    principal = require_principal()
    return {
        "registered": scheduler.list_registered_jobs(),
        "runs": await scheduler.list_jobs(
            limit=20,
            user_id=None if principal.is_admin else principal.user_id,
        ),
    }


app = create_app()
