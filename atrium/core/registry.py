"""Pluggable module, tool, and background job registry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI

if TYPE_CHECKING:
    from atrium.core.scheduler import JobContext

ToolHandler = Callable[[dict[str, Any]], Awaitable[Any]]
JobHandler = Callable[["JobContext"], Awaitable[Any]]


@dataclass(frozen=True)
class ToolDef:
    """OpenAI-compatible tool definition bound to an async Python handler."""

    module: str
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    read_only: bool = True

    @property
    def full_name(self) -> str:
        """Human-readable qualified name (used in API/SSE/audit logs)."""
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
    """Base contract for every Atrium pillar (System, Docs, Finance, Inbox, Coding)."""

    name: str
    description: str = ""

    def router(self) -> APIRouter | None:
        """Optional FastAPI router mounted under `/v1/<module.name>`."""
        return None

    def tools(self) -> list[ToolDef]:
        """Optional list of LLM tools exposed to chat."""
        return []

    def jobs(self) -> list[JobDef]:
        """Optional list of scheduled/background jobs."""
        return []


class ModuleRegistry:
    """Central registry holding all active modules, tools, and jobs."""

    def __init__(self) -> None:
        self._modules: dict[str, AtriumModule] = {}
        self._tools_by_openai_name: dict[str, ToolDef] = {}
        self._tools_by_full_name: dict[str, ToolDef] = {}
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

        for job in module.jobs():
            if job.full_name in self._jobs:
                raise ValueError(f"Duplicate job name: {job.full_name!r}")
            self._jobs[job.full_name] = job

    def mount_routers(self, app: FastAPI) -> None:
        for module in self._modules.values():
            router = module.router()
            if router is not None:
                app.include_router(router, prefix=f"/v1/{module.name}")

    def openai_tools(self) -> list[dict[str, Any]]:
        return [tool.to_openai_schema() for tool in self._tools_by_openai_name.values()]

    def resolve_tool(self, name: str) -> ToolDef | None:
        return self._tools_by_openai_name.get(name) or self._tools_by_full_name.get(name)

    def list_tools(self) -> list[dict[str, Any]]:
        return [tool.to_public_dict() for tool in self._tools_by_full_name.values()]

    def list_modules(self) -> list[dict[str, Any]]:
        return [
            {
                "name": module.name,
                "description": module.description,
                "has_router": module.router() is not None,
                "tools": [t.full_name for t in module.tools()],
                "jobs": [j.full_name for j in module.jobs()],
            }
            for module in self._modules.values()
        ]

    def all_jobs(self) -> list[JobDef]:
        return list(self._jobs.values())
