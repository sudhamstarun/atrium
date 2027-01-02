"""Base protocol and normalized models for task providers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

TaskPriority = Literal["high", "medium", "low"]
TaskStatus = Literal["open", "completed"]


class TaskProviderError(RuntimeError):
    """Raised when an external task provider request fails."""


@dataclass(frozen=True)
class ExternalProject:
    """Normalized task list or project from an external provider."""

    external_id: str
    name: str
    color: str | None = None
    closed: bool = False
    sort_order: int = 0


@dataclass(frozen=True)
class ExternalTask:
    """Normalized task item from an external provider."""

    external_id: str
    external_project_id: str
    title: str
    content: str = ""
    priority: TaskPriority = "low"
    raw_priority: int = 0
    status: TaskStatus = "open"
    due_at: str | None = None
    start_at: str | None = None
    is_all_day: bool = False
    timezone: str | None = None
    tags: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    sort_order: int = 0
    completed_at: str | None = None


@runtime_checkable
class TaskProvider(Protocol):
    """Async contract implemented by every task backend (TickTick, Vikunja, Todoist)."""

    provider_name: str

    async def list_projects(self) -> list[ExternalProject]:
        """List all projects/lists visible to the connected account."""
        ...

    async def list_open_tasks(self, projects: list[ExternalProject]) -> list[ExternalTask]:
        """Fetch all open tasks across Inbox and active projects."""
        ...

    async def create_task(
        self,
        *,
        title: str,
        external_project_id: str | None = None,
        content: str = "",
        priority: TaskPriority | None = None,
        due_at: str | None = None,
        is_all_day: bool | None = None,
        timezone_name: str | None = None,
        tags: list[str] | None = None,
    ) -> ExternalTask:
        """Create a task in the external provider and return the saved task."""
        ...

    async def update_task(
        self,
        *,
        external_id: str,
        external_project_id: str,
        title: str | None = None,
        content: str | None = None,
        priority: TaskPriority | None = None,
        due_at: str | None = None,
        clear_due_at: bool = False,
        is_all_day: bool | None = None,
        timezone_name: str | None = None,
        tags: list[str] | None = None,
    ) -> ExternalTask:
        """Update an existing task in the external provider."""
        ...

    async def complete_task(self, *, external_project_id: str, external_id: str) -> None:
        """Mark an existing task as completed in the external provider."""
        ...
