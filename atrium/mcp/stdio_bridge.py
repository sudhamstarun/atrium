"""Stdio MCP bridge forwarding local stdio clients to the single Atrium HTTP process."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from mcp import types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.request_state import ServerRequestContext
from mcp.server.stdio import stdio_server

from atrium import __version__
from atrium.config import Settings
from atrium.core.secrets import build_secret_store
from atrium.core.security import load_api_token

logger = logging.getLogger(__name__)


async def run_stdio_bridge(
    *,
    url: str | None = None,
    token: str | None = None,
    settings: Settings | None = None,
) -> int:
    """Proxy stdio MCP JSON-RPC calls to `http://127.0.0.1:<port>/mcp` with Bearer auth."""
    cfg = settings or Settings()
    target_url = (url or f"http://{cfg.host}:{cfg.port}/mcp").rstrip("/")

    resolved_token = token
    if not resolved_token:
        store = build_secret_store(cfg)
        resolved_token = await load_api_token(store, cfg)
    if not resolved_token:
        raise RuntimeError(
            "No Atrium Bearer token found. Run `atrium token` (1Password) or set "
            "ATRIUM_API_TOKEN with ATRIUM_SECRETS_BACKEND=env."
        )

    headers = {"Authorization": f"Bearer {resolved_token}"}
    http_client = create_mcp_http_client(headers=headers)

    async with http_client:
        async with streamable_http_client(target_url, http_client=http_client) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as upstream:
                await upstream.initialize()

                async def on_list_tools(
                    _ctx: ServerRequestContext[Any],
                    params: types.PaginatedRequestParams | None,
                ) -> types.ListToolsResult:
                    return await upstream.list_tools(params=params)

                async def on_call_tool(
                    _ctx: ServerRequestContext[Any],
                    params: types.CallToolRequestParams,
                ) -> types.CallToolResult:
                    res = await upstream.call_tool(params.name, params.arguments)
                    assert isinstance(res, types.CallToolResult)
                    return res

                async def on_list_resources(
                    _ctx: ServerRequestContext[Any],
                    params: types.PaginatedRequestParams | None,
                ) -> types.ListResourcesResult:
                    return await upstream.list_resources(params=params)

                async def on_read_resource(
                    _ctx: ServerRequestContext[Any],
                    params: types.ReadResourceRequestParams,
                ) -> types.ReadResourceResult:
                    res = await upstream.read_resource(str(params.uri))
                    assert isinstance(res, types.ReadResourceResult)
                    return res

                proxy = Server(
                    name="atrium-stdio-bridge",
                    version=__version__,
                    on_list_tools=on_list_tools,
                    on_call_tool=on_call_tool,
                    on_list_resources=on_list_resources,
                    on_read_resource=on_read_resource,
                )
                async with stdio_server() as (stdio_read, stdio_write):
                    await proxy.run(
                        stdio_read,
                        stdio_write,
                        proxy.create_initialization_options(),
                    )
    return 0


def main_stdio_bridge(*, url: str | None = None, token: str | None = None) -> int:
    return asyncio.run(run_stdio_bridge(url=url, token=token))
