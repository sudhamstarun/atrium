"""Streamable HTTP MCP ASGI server dynamically exposing ModuleRegistry tools & resources."""

from __future__ import annotations

import json
import logging
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.request_state import ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings

from atrium import __version__
from atrium.core.auth import require_principal
from atrium.core.db import Database
from atrium.core.registry import ModuleRegistry

logger = logging.getLogger(__name__)


def build_mcp_server(
    *,
    registry: ModuleRegistry,
    db: Database,
    actor: str = "mcp",
) -> Server:
    """Create a low-level MCP Server wired directly to Atrium's ModuleRegistry & Firewall."""

    async def on_list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        tools = [
            types.Tool(
                name=t.full_name,
                description=t.description,
                input_schema=t.parameters,
                annotations=types.ToolAnnotations(
                    read_only_hint=t.read_only,
                    destructive_hint=not t.read_only,
                ),
            )
            for t in registry.all_tools()
        ]
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(
        _ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        principal = require_principal()
        effective_actor = actor if principal.auth_method == "bootstrap_token" else principal.actor
        outcome = await registry.execute_tool(
            params.name,
            dict(params.arguments or {}),
            db=db,
            actor=effective_actor,
            user_id=principal.user_id,
        )
        payload = outcome["result"]
        if (
            outcome["status"] == "ok"
            and isinstance(payload, dict)
            and payload.get("kind") == "image"
            and isinstance(payload.get("data_base64"), str)
        ):
            meta = {k: v for k, v in payload.items() if k != "data_base64"}
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=json.dumps(meta, ensure_ascii=False, default=str)),
                    types.ImageContent(
                        type="image",
                        data=payload["data_base64"],
                        mime_type=str(payload.get("mime_type") or "image/jpeg"),
                    ),
                ],
                is_error=False,
            )
        if isinstance(payload, str):
            text = payload
        else:
            text = json.dumps(payload, ensure_ascii=False, default=str)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            is_error=(outcome["status"] == "error"),
        )

    async def on_list_resources(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListResourcesResult:
        resources = [
            types.Resource(
                uri=r.uri,
                name=r.name,
                description=r.description,
                mime_type=r.mime_type,
            )
            for r in registry.all_resources()
        ]
        return types.ListResourcesResult(resources=resources)

    async def on_read_resource(
        _ctx: ServerRequestContext[Any],
        params: types.ReadResourceRequestParams,
    ) -> types.ReadResourceResult:
        require_principal()
        res_def, data = await registry.read_resource(str(params.uri))
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=res_def.uri,
                    mime_type=res_def.mime_type,
                    text=text,
                )
            ]
        )

    return Server(
        name="atrium",
        version=__version__,
        description="Private, local-first personal AI backend (tools, resources, approval firewall).",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
    )


def build_mcp_http_app(
    *,
    registry: ModuleRegistry,
    db: Database,
    stateless: bool = True,
    json_response: bool = True,
) -> tuple[StreamableHTTPSessionManager, StreamableHTTPASGIApp]:
    """Build the Streamable HTTP session manager and ASGI app to mount at `/mcp`.

    The caller (FastAPI lifespan) must enter `async with session_manager.run():`.
    """
    mcp_server = build_mcp_server(registry=registry, db=db, actor="mcp:http")
    # Atrium is protected by BearerAuthMiddleware + loopback/Tailscale Serve,
    # so DNS-rebinding Host checks would falsely reject Tailscale HTTPS & ASGI testserver.
    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=json_response,
        stateless=stateless,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return session_manager, StreamableHTTPASGIApp(session_manager)
