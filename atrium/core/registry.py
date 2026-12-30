"""Pluggable module, tool, resource, and background job registry with Tool Firewall."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI

from atrium.core.approvals import create_approval, record_audit
from atrium.core.auth import ADMIN_USER_ID, get_current_principal

if TYPE_CHECKING:
    from atrium.core.db import Database
    from atrium.core.scheduler import JobContext

logger = logging.getLogger(__name__)

ToolHandler = Callable[[dict[str, Any]], Awaitable[Any]]
ResourceHandler = Callable[[], Awaitable[Any]]
JobHandler = Callable[["JobContext"], Awaitable[Any]]


@dataclass(frozen=True)
class ToolDef:
    """OpenAI- and MCP-compatible tool definition bound to an async Python handler."""

    module: str
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    read_only: bool = True

    @property
    def full_name(self) -> str:
        """Human-readable qualified name (used in API/SSE/MCP/audit logs)."""
        return f"{self.module}.{self.name}"

    @property
    def openai_name(self) -> str:
        """Strict function name safe for OpenAI-compatible validators (no dots)."""
        return f"{self.module}__{self.name}"

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.openai_name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "name": self.name,
            "full_name": self.full_name,
            "openai_name": self.openai_name,
            "description": self.description,
            "read_only": self.read_only,
            "parameters": self.parameters,
        }


@dataclass(frozen=True)
class ResourceDef:
    """Read-only MCP resource exposed by a module (e.g. `atrium://mail/digest`)."""

    uri: str
    name: str
    description: str
    handler: ResourceHandler
    mime_type: str = "application/json"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mime_type": self.mime_type,
        }


@dataclass(frozen=True)
class JobDef:
    """Scheduled or ad-hoc background job registered by a module."""

    module: str
    name: str
    handler: JobHandler
    description: str = ""
    interval_seconds: float | None = None
    run_on_startup: bool = False
    default_payload: dict[str, Any] = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        return f"{self.module}.{self.name}"


class AtriumModule:
    """Base contract for every Atrium pillar (System, Mail, Docs, Finance, Coding)."""

    name: str
    description: str = ""

    def router(self) -> APIRouter | None:
        """Optional FastAPI router mounted under `/v1/<module.name>`."""
        return None

    def tools(self) -> list[ToolDef]:
        """Optional list of LLM/MCP tools."""
        return []

    def resources(self) -> list[ResourceDef]:
        """Optional list of read-only MCP resources."""
        return []

    def jobs(self) -> list[JobDef]:
        """Optional list of scheduled/background jobs."""
        return []


class ModuleRegistry:
    """Central registry holding all active modules, tools, resources, and jobs."""

    def __init__(self) -> None:
        self._modules: dict[str, AtriumModule] = {}
        self._tools_by_openai_name: dict[str, ToolDef] = {}
        self._tools_by_full_name: dict[str, ToolDef] = {}
        self._resources: dict[str, ResourceDef] = {}
        self._jobs: dict[str, JobDef] = {}

    def register(self, module: AtriumModule) -> None:
        if module.name in self._modules:
            raise ValueError(f"Duplicate module name: {module.name!r}")
        self._modules[module.name] = module

        for tool in module.tools():
            if tool.openai_name in self._tools_by_openai_name:
                raise ValueError(f"Duplicate tool name: {tool.openai_name!r}")
            self._tools_by_openai_name[tool.openai_name] = tool
            self._tools_by_full_name[tool.full_name] = tool

        for resource in module.resources():
            self.register_resource(resource)

        for job in module.jobs():
            if job.full_name in self._jobs:
                raise ValueError(f"Duplicate job name: {job.full_name!r}")
            self._jobs[job.full_name] = job

    def register_resource(self, resource: ResourceDef) -> None:
        """Register a standalone or module-owned MCP resource."""
        if resource.uri in self._resources:
            raise ValueError(f"Duplicate resource URI: {resource.uri!r}")
        self._resources[resource.uri] = resource

    def mount_routers(self, app: FastAPI) -> None:
        for module in self._modules.values():
            router = module.router()
            if router is not None:
                app.include_router(router, prefix=f"/v1/{module.name}")

    def openai_tools(self) -> list[dict[str, Any]]:
        return [tool.to_openai_schema() for tool in self._tools_by_openai_name.values()]

    def resolve_tool(self, name: str) -> ToolDef | None:
        return self._tools_by_openai_name.get(name) or self._tools_by_full_name.get(name)

    def all_tools(self) -> list[ToolDef]:
        return list(self._tools_by_full_name.values())

    def list_tools(self) -> list[dict[str, Any]]:
        return [tool.to_public_dict() for tool in self._tools_by_full_name.values()]

    def all_resources(self) -> list[ResourceDef]:
        return list(self._resources.values())

    def list_resources(self) -> list[dict[str, Any]]:
        return [res.to_public_dict() for res in self._resources.values()]

    def resolve_resource(self, uri: str) -> ResourceDef | None:
        return self._resources.get(uri)

    async def read_resource(self, uri: str) -> tuple[ResourceDef, Any]:
        res = self._resources.get(uri)
        if res is None:
            raise KeyError(f"Unknown resource URI: {uri!r}")
        return res, await res.handler()

    def list_modules(self) -> list[dict[str, Any]]:
        return [
            {
                "name": module.name,
                "description": module.description,
                "has_router": module.router() is not None,
                "tools": [t.full_name for t in module.tools()],
                "resources": [r.uri for r in module.resources()],
                "jobs": [j.full_name for j in module.jobs()],
            }
            for module in self._modules.values()
        ]

    def all_jobs(self) -> list[JobDef]:
        return list(self._jobs.values())

    def get_job(self, full_name: str) -> JobDef | None:
        return self._jobs.get(full_name)

    async def execute_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        db: Database,
        actor: str,
        conversation_id: str | None = None,
        call_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Central Tool Execution, Audit & Approval Firewall.

        - Unknown tool: logs `tool.executed` with `status='error'`, returns error payload.
        - `read_only=False`: does NOT run the handler; queues a `pending` approval instead.
        - `read_only=True`: executes handler and logs `tool.executed` (`ok` or `error`).
        """
        principal = get_current_principal()
        owner_id = user_id or (principal.user_id if principal is not None else ADMIN_USER_ID)
        tool_def = self.resolve_tool(tool_name)
        display_name = tool_def.full_name if tool_def else tool_name
        t0 = time.monotonic()

        if tool_def is None:
            duration_ms = int((time.monotonic() - t0) * 1000)
            result: Any = {"error": f"Unknown tool: {tool_name}"}
            await record_audit(
                db,
                user_id=owner_id,
                actor=actor,
                module=None,
                action="tool.executed",
                target_type="tool",
                target_id=display_name,
                status="error",
                detail={"call_id": call_id, "arguments": args, "error": result["error"]},
            )
            return {
                "status": "error",
                "name": display_name,
                "module": None,
                "read_only": None,
                "result": result,
                "duration_ms": duration_ms,
            }

        # Approval firewall: write/mutating tools never execute directly from an agent turn.
        if not tool_def.read_only:
            summary = f"Requested write tool {tool_def.full_name} by {actor}"
            approval = await create_approval(
                db,
                user_id=owner_id,
                module=tool_def.module,
                action=tool_def.full_name,
                summary=summary,
                payload=args,
                conversation_id=conversation_id,
                actor=actor,
            )
            duration_ms = int((time.monotonic() - t0) * 1000)
            await record_audit(
                db,
                user_id=owner_id,
                actor=actor,
                module=tool_def.module,
                action="tool.approval_required",
                target_type="tool",
                target_id=tool_def.full_name,
                status="denied",
                detail={
                    "call_id": call_id,
                    "approval_id": approval["id"],
                    "arguments": args,
                    "duration_ms": duration_ms,
                },
            )
            return {
                "status": "pending_approval",
                "name": tool_def.full_name,
                "module": tool_def.module,
                "read_only": False,
                "result": {
                    "status": "pending_approval",
                    "approval_id": approval["id"],
                    "tool": tool_def.full_name,
                    "summary": approval["summary"],
                    "message": (
                        f"Action '{tool_def.full_name}' requires user approval and was queued "
                        f"as approval {approval['id']}."
                    ),
                },
                "duration_ms": duration_ms,
            }

        # Read-only tool: execute and audit.
        try:
            result = await tool_def.handler(args)
            status = "ok"
            err_msg: str | None = None
        except Exception as exc:
            logger.exception("Tool %s failed", tool_def.full_name)
            result = {"error": str(exc)}
            status = "error"
            err_msg = str(exc)

        duration_ms = int((time.monotonic() - t0) * 1000)
        detail: dict[str, Any] = {
            "call_id": call_id,
            "read_only": True,
            "arguments": args,
            "duration_ms": duration_ms,
        }
        if err_msg is not None:
            detail["error"] = err_msg

        await record_audit(
            db,
            user_id=owner_id,
            actor=actor,
            module=tool_def.module,
            action="tool.executed",
            target_type="tool",
            target_id=tool_def.full_name,
            status=status,
            detail=detail,
        )
        return {
            "status": status,
            "name": tool_def.full_name,
            "module": tool_def.module,
            "read_only": True,
            "result": result,
            "duration_ms": duration_ms,
        }
