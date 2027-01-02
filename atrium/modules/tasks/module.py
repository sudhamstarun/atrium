"""Pillar #2 — Provider-agnostic Tasks REST, MCP, and background sync module."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from atrium.config import Settings
from atrium.core.approvals import record_audit
from atrium.core.auth import (
    ADMIN_USER_ID,
    AuthForbiddenError,
    AuthPrincipal,
    require_principal,
    require_scope,
)
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.registry import AtriumModule, JobDef, ResourceDef, ToolDef
from atrium.core.scheduler import JobContext, Scheduler
from atrium.core.secrets import SecretStore
from atrium.modules.tasks.providers.base import TaskPriority, TaskProvider, TaskProviderError
from atrium.modules.tasks.providers.ticktick import TickTickProvider
from atrium.modules.tasks.sync import (
    format_task_row,
    query_today_tasks,
    sync_task_account,
    upsert_task_item,
)

logger = logging.getLogger(__name__)

TaskProviderFactory = Callable[[dict[str, Any], SecretStore, Settings], TaskProvider]


class CreateTaskRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(default="", max_length=4000)
    account: str | None = None
    project: str | None = None
    priority: TaskPriority | None = None
    due_at: str | None = None
    is_all_day: bool | None = None
    timezone: str | None = None
    tags: list[str] = Field(default_factory=list)


class UpdateTaskRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    content: str | None = Field(default=None, max_length=4000)
    priority: TaskPriority | None = None
    due_at: str | None = None
    clear_due_at: bool = False
    is_all_day: bool | None = None
    timezone: str | None = None
    tags: list[str] | None = None


class SyncTasksRequest(BaseModel):
    account: str | None = None


def tasks_secret_item_title(
    label: str,
    *,
    user_id: str = ADMIN_USER_ID,
    user_slug: str | None = None,
) -> str:
    """Build the 1Password item title for a user's task provider credential."""
    cleaned = label.strip()
    if user_id == ADMIN_USER_ID or not user_slug:
        return f"Tasks - {cleaned}"
    return f"Tasks - {user_slug.strip()} - {cleaned}"


def _parse_config_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def default_task_provider_factory(
    account: dict[str, Any],
    secret_store: SecretStore,
    settings: Settings,
) -> TaskProvider:
    cfg = _parse_config_json(account.get("config_json"))
    provider_kind = str(account["provider"]).strip().lower()
    if provider_kind == "ticktick":
        return TickTickProvider(
            secret_ref=str(account["secret_ref"]),
            secret_store=secret_store,
            inbox_project_id=str(cfg["inbox_project_id"]).strip() if cfg.get("inbox_project_id") else None,
            default_timezone=str(cfg.get("timezone") or settings.tasks_default_timezone),
            timeout_seconds=settings.tasks_api_timeout_seconds,
        )
    raise ValueError(f"Unsupported task provider: {provider_kind!r}")


async def add_task_account(
    db: Database,
    *,
    user_id: str = ADMIN_USER_ID,
    label: str,
    provider: str,
    secret_ref: str,
    config: dict[str, Any] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Create or update a task provider account row for a user."""
    cleaned_label = label.strip()
    if not cleaned_label:
        raise ValueError("Task account label cannot be empty.")
    now = utc_now_iso()
    cfg_json = json.dumps(config or {}, ensure_ascii=False)
    existing = await db.fetchone(
        "SELECT id FROM task_accounts WHERE user_id = ? AND label = ?",
        (user_id, cleaned_label),
    )
    if existing is None:
        account_id = new_id()
        await db.execute(
            """
            INSERT INTO task_accounts (
                id, user_id, label, provider, secret_ref, config_json, enabled, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                user_id,
                cleaned_label,
                provider.strip().lower(),
                secret_ref.strip(),
                cfg_json,
                1 if enabled else 0,
                now,
                now,
            ),
        )
    else:
        account_id = str(existing["id"])
        await db.execute(
            """
            UPDATE task_accounts
            SET provider = ?, secret_ref = ?, config_json = ?, enabled = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                provider.strip().lower(),
                secret_ref.strip(),
                cfg_json,
                1 if enabled else 0,
                now,
                account_id,
            ),
        )
    row = await db.fetchone("SELECT * FROM task_accounts WHERE id = ?", (account_id,))
    assert row is not None
    return row


async def remove_task_account(
    db: Database,
    label: str,
    *,
    user_id: str = ADMIN_USER_ID,
) -> bool:
    """Remove a user's task account and its cascaded cached projects/items."""
    existing = await db.fetchone(
        "SELECT id FROM task_accounts WHERE user_id = ? AND label = ?",
        (user_id, label.strip()),
    )
    if existing is None:
        return False
    await db.execute("DELETE FROM task_accounts WHERE id = ?", (existing["id"],))
    return True


def _req_tasks_scope(scope: str) -> AuthPrincipal:
    try:
        return require_scope(scope)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


class TasksModule(AtriumModule):
    """Atrium Pillar #2: Provider-agnostic Tasks sync, today view, and reversible writes."""

    name = "tasks"
    description = "Provider-agnostic tasks sync, today/overdue queries, and reversible task writes."

    def __init__(
        self,
        *,
        db: Database,
        secret_store: SecretStore,
        settings: Settings,
        scheduler_getter: Callable[[], Scheduler | None] | None = None,
        provider_factory: TaskProviderFactory | None = None,
    ) -> None:
        self._db = db
        self._secret_store = secret_store
        self._settings = settings
        self._scheduler_getter = scheduler_getter
        self._provider_factory = provider_factory or default_task_provider_factory

    def _build_provider(self, account: dict[str, Any]) -> TaskProvider:
        return self._provider_factory(account, self._secret_store, self._settings)

    async def _effective_timezone(self, user_id: str, override_tz: str | None = None) -> str:
        if override_tz and override_tz.strip():
            return override_tz.strip()
        row = await self._db.fetchone(
            """
            SELECT config_json FROM task_accounts
            WHERE user_id = ? AND enabled = 1
            ORDER BY created_at ASC
            LIMIT 1
            """,
            (user_id,),
        )
        if row is not None:
            cfg = _parse_config_json(row.get("config_json"))
            tz = str(cfg.get("timezone") or "").strip()
            if tz:
                return tz
        return self._settings.tasks_default_timezone

    async def list_accounts(self, *, user_id: str) -> list[dict[str, Any]]:
        rows = await self._db.fetchall(
            """
            SELECT id, label, provider, enabled, config_json, last_synced_at, last_error, created_at
            FROM task_accounts
            WHERE user_id = ?
            ORDER BY created_at ASC
            """,
            (user_id,),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            cfg = _parse_config_json(row.get("config_json"))
            out.append(
                {
                    "id": row["id"],
                    "label": row["label"],
                    "provider": row["provider"],
                    "enabled": bool(row["enabled"]),
                    "timezone": cfg.get("timezone") or self._settings.tasks_default_timezone,
                    "last_synced_at": row["last_synced_at"],
                    "last_error": row["last_error"],
                    "created_at": row["created_at"],
                }
            )
        return out

    async def list_projects(self, *, user_id: str, include_closed: bool = False) -> list[dict[str, Any]]:
        where_closed = "" if include_closed else "AND p.closed = 0"
        rows = await self._db.fetchall(
            f"""
            SELECT p.id, p.external_id, p.name, p.color, p.closed, p.sort_order, p.synced_at,
                   a.label AS account_label, a.provider AS account_provider
            FROM task_projects p
            JOIN task_accounts a ON a.id = p.account_id
            WHERE p.user_id = ? AND a.enabled = 1 {where_closed}
            ORDER BY p.sort_order ASC, p.name ASC
            """,
            (user_id,),
        )
        return [
            {
                "id": r["id"],
                "external_id": r["external_id"],
                "name": r["name"],
                "color": r["color"],
                "closed": bool(r["closed"]),
                "sort_order": int(r["sort_order"] or 0),
                "account": r["account_label"],
                "provider": r["account_provider"],
                "synced_at": r["synced_at"],
            }
            for r in rows
        ]

    async def _resolve_account(
        self,
        *,
        user_id: str,
        account_label: str | None = None,
    ) -> dict[str, Any]:
        if account_label and account_label.strip():
            row = await self._db.fetchone(
                "SELECT * FROM task_accounts WHERE user_id = ? AND label = ? AND enabled = 1",
                (user_id, account_label.strip()),
            )
            if row is None:
                raise KeyError(f"Enabled task account {account_label!r} not found.")
            return row
        row = await self._db.fetchone(
            "SELECT * FROM task_accounts WHERE user_id = ? AND enabled = 1 ORDER BY created_at ASC LIMIT 1",
            (user_id,),
        )
        if row is None:
            raise KeyError("No enabled task accounts configured.")
        return row

    async def _project_id_map(self, account_id: str) -> dict[str, str]:
        rows = await self._db.fetchall(
            "SELECT id, external_id FROM task_projects WHERE account_id = ?",
            (account_id,),
        )
        return {str(r["external_id"]): str(r["id"]) for r in rows}

    async def _resolve_external_project_id(
        self,
        *,
        account_id: str,
        project_selector: str | None,
    ) -> str | None:
        if not project_selector or not project_selector.strip():
            return None
        cleaned = project_selector.strip()
        if cleaned.lower() == "inbox":
            return "inbox"
        row = await self._db.fetchone(
            """
            SELECT external_id FROM task_projects
            WHERE account_id = ? AND (id = ? OR external_id = ? OR lower(name) = lower(?))
            LIMIT 1
            """,
            (account_id, cleaned, cleaned, cleaned),
        )
        if row is None:
            raise KeyError(f"Task project {project_selector!r} not found.")
        return str(row["external_id"])

    async def sync_accounts(
        self,
        *,
        user_id: str | None = None,
        account_label: str | None = None,
    ) -> dict[str, Any]:
        sql = "SELECT * FROM task_accounts WHERE enabled = 1"
        params: list[Any] = []
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if account_label:
            sql += " AND label = ?"
            params.append(account_label.strip())
        sql += " ORDER BY created_at ASC"
        accounts = await self._db.fetchall(sql, params)

        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for account in accounts:
            try:
                provider = self._build_provider(account)
                res = await sync_task_account(self._db, account=account, provider=provider)
                results.append(res)
            except Exception as exc:
                errors.append({"account": account["label"], "error": str(exc)})

        return {
            "synced_count": len(results),
            "error_count": len(errors),
            "results": results,
            "errors": errors,
        }

    async def find_items(
        self,
        *,
        user_id: str,
        display_tz: str,
        status: Literal["open", "completed", "all"] = "open",
        due: Literal["overdue", "today", "upcoming", "none", "all"] = "all",
        project: str | None = None,
        priority: TaskPriority | None = None,
        q: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where = ["t.user_id = ?", "a.enabled = 1"]
        params: list[Any] = [user_id]
        if status != "all":
            where.append("t.status = ?")
            params.append(status)
        if priority is not None:
            where.append("t.priority = ?")
            params.append(priority)
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            where.append("(lower(t.title) LIKE ? OR lower(t.content) LIKE ?)")
            params.extend([like, like])

        rows = await self._db.fetchall(
            f"""
            SELECT t.*, p.name AS project_name, a.label AS account_label, a.provider AS account_provider
            FROM task_items t
            JOIN task_accounts a ON a.id = t.account_id
            LEFT JOIN task_projects p ON p.id = t.project_id
            WHERE {' AND '.join(where)}
            ORDER BY CASE WHEN t.due_at IS NULL THEN 1 ELSE 0 END, t.due_at ASC, t.sort_order ASC
            """,
            params,
        )

        items = [format_task_row(r, display_tz=display_tz) for r in rows]
        if due != "all":
            items = [i for i in items if i["due_bucket"] == due]
        if project and project.strip():
            needle = project.strip().lower()
            items = [
                i
                for i in items
                if (i["project_id"] or "").lower() == needle
                or (i["external_project_id"] or "").lower() == needle
                or needle in (i["project_name"] or "").lower()
            ]
        return items[: max(1, min(limit, 200))]

    async def _create_task_impl(
        self,
        *,
        principal: AuthPrincipal,
        title: str,
        content: str = "",
        account_label: str | None = None,
        project: str | None = None,
        priority: TaskPriority | None = None,
        due_at: str | None = None,
        is_all_day: bool | None = None,
        timezone_name: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        account = await self._resolve_account(user_id=principal.user_id, account_label=account_label)
        ext_project_id = await self._resolve_external_project_id(
            account_id=str(account["id"]),
            project_selector=project,
        )
        display_tz = await self._effective_timezone(principal.user_id, timezone_name)
        provider = self._build_provider(account)
        created = await provider.create_task(
            title=title,
            external_project_id=ext_project_id,
            content=content,
            priority=priority,
            due_at=due_at,
            is_all_day=is_all_day,
            timezone_name=display_tz,
            tags=tags,
        )
        project_map = await self._project_id_map(str(account["id"]))
        saved = await upsert_task_item(
            self._db,
            user_id=principal.user_id,
            account_id=str(account["id"]),
            project_id_map=project_map,
            task=created,
            synced_at=utc_now_iso(),
        )
        joined = await self._fetch_joined_item(str(saved["id"]), principal.user_id)
        assert joined is not None
        return format_task_row(joined, display_tz=display_tz)

    async def _update_task_impl(
        self,
        *,
        principal: AuthPrincipal,
        item_id: str,
        title: str | None = None,
        content: str | None = None,
        priority: TaskPriority | None = None,
        due_at: str | None = None,
        clear_due_at: bool = False,
        is_all_day: bool | None = None,
        timezone_name: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        existing = await self._db.fetchone(
            "SELECT * FROM task_items WHERE id = ? AND user_id = ?",
            (item_id, principal.user_id),
        )
        if existing is None:
            raise KeyError(f"Task item {item_id!r} not found.")
        account = await self._db.fetchone(
            "SELECT * FROM task_accounts WHERE id = ? AND user_id = ?",
            (existing["account_id"], principal.user_id),
        )
        if account is None:
            raise KeyError("Parent task account not found.")

        display_tz = await self._effective_timezone(principal.user_id, timezone_name)
        provider = self._build_provider(account)
        updated = await provider.update_task(
            external_id=str(existing["external_id"]),
            external_project_id=str(existing["external_project_id"]),
            title=title,
            content=content,
            priority=priority,
            due_at=due_at,
            clear_due_at=clear_due_at,
            is_all_day=is_all_day,
            timezone_name=display_tz,
            tags=tags,
        )
        project_map = await self._project_id_map(str(account["id"]))
        await upsert_task_item(
            self._db,
            user_id=principal.user_id,
            account_id=str(account["id"]),
            project_id_map=project_map,
            task=updated,
            synced_at=utc_now_iso(),
        )
        joined = await self._fetch_joined_item(item_id, principal.user_id)
        assert joined is not None
        return format_task_row(joined, display_tz=display_tz)

    async def _complete_task_impl(
        self,
        *,
        principal: AuthPrincipal,
        item_id: str,
    ) -> dict[str, Any]:
        existing = await self._db.fetchone(
            "SELECT * FROM task_items WHERE id = ? AND user_id = ?",
            (item_id, principal.user_id),
        )
        if existing is None:
            raise KeyError(f"Task item {item_id!r} not found.")
        account = await self._db.fetchone(
            "SELECT * FROM task_accounts WHERE id = ? AND user_id = ?",
            (existing["account_id"], principal.user_id),
        )
        if account is None:
            raise KeyError("Parent task account not found.")

        provider = self._build_provider(account)
        await provider.complete_task(
            external_project_id=str(existing["external_project_id"]),
            external_id=str(existing["external_id"]),
        )
        now = utc_now_iso()
        await self._db.execute(
            """
            UPDATE task_items
            SET status = 'completed', completed_at = ?, synced_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, now, item_id),
        )
        display_tz = await self._effective_timezone(principal.user_id)
        joined = await self._fetch_joined_item(item_id, principal.user_id)
        assert joined is not None
        return format_task_row(joined, display_tz=display_tz)

    async def _fetch_joined_item(self, item_id: str, user_id: str) -> dict[str, Any] | None:
        return await self._db.fetchone(
            """
            SELECT t.*, p.name AS project_name, a.label AS account_label, a.provider AS account_provider
            FROM task_items t
            JOIN task_accounts a ON a.id = t.account_id
            LEFT JOIN task_projects p ON p.id = t.project_id
            WHERE t.id = ? AND t.user_id = ?
            """,
            (item_id, user_id),
        )

    # --- FastAPI Router (/v1/tasks/*) ---

    def router(self) -> APIRouter:
        router = APIRouter(tags=["tasks"])

        @router.get("/today")
        async def get_today_tasks(
            limit: int = Query(default=20, ge=1, le=100),
            tz: str | None = Query(default=None),
            include_upcoming: bool = Query(default=False),
        ) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:read")
            display_tz = await self._effective_timezone(principal.user_id, tz)
            return await query_today_tasks(
                self._db,
                user_id=principal.user_id,
                display_tz=display_tz,
                limit=limit,
                include_upcoming=include_upcoming,
            )

        @router.get("/items")
        async def list_task_items(
            status: Literal["open", "completed", "all"] = Query(default="open"),
            due: Literal["overdue", "today", "upcoming", "none", "all"] = Query(default="all"),
            project: str | None = Query(default=None),
            priority: TaskPriority | None = Query(default=None),
            q: str | None = Query(default=None),
            limit: int = Query(default=50, ge=1, le=200),
            tz: str | None = Query(default=None),
        ) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:read")
            display_tz = await self._effective_timezone(principal.user_id, tz)
            items = await self.find_items(
                user_id=principal.user_id,
                display_tz=display_tz,
                status=status,
                due=due,
                project=project,
                priority=priority,
                q=q,
                limit=limit,
            )
            return {"count": len(items), "timezone": display_tz, "items": items}

        @router.get("/projects")
        async def get_projects(include_closed: bool = Query(default=False)) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:read")
            projects = await self.list_projects(
                user_id=principal.user_id,
                include_closed=include_closed,
            )
            return {"count": len(projects), "projects": projects}

        @router.get("/accounts")
        async def get_accounts() -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:read")
            accounts = await self.list_accounts(user_id=principal.user_id)
            return {"accounts": accounts}

        @router.post("/sync")
        async def post_sync(body: SyncTasksRequest | None = None) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:write")
            result = await self.sync_accounts(
                user_id=principal.user_id,
                account_label=body.account if body else None,
            )
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module="tasks",
                action="tasks.sync",
                target_type="task_account",
                target_id=body.account if body and body.account else "all",
                status="ok" if result["error_count"] == 0 else "error",
                detail=result,
            )
            return result

        @router.post("/items", status_code=201)
        async def post_create_item(body: CreateTaskRequest) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:write")
            try:
                item = await self._create_task_impl(
                    principal=principal,
                    title=body.title,
                    content=body.content,
                    account_label=body.account,
                    project=body.project,
                    priority=body.priority,
                    due_at=body.due_at,
                    is_all_day=body.is_all_day,
                    timezone_name=body.timezone,
                    tags=body.tags,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except (TaskProviderError, ValueError) as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module="tasks",
                action="tasks.create_task",
                target_type="task_item",
                target_id=item["id"],
                status="ok",
                detail={"title": item["title"], "project": item["project_name"]},
            )
            return {"item": item}

        @router.patch("/items/{item_id}")
        async def patch_update_item(item_id: str, body: UpdateTaskRequest) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:write")
            try:
                item = await self._update_task_impl(
                    principal=principal,
                    item_id=item_id,
                    title=body.title,
                    content=body.content,
                    priority=body.priority,
                    due_at=body.due_at,
                    clear_due_at=body.clear_due_at,
                    is_all_day=body.is_all_day,
                    timezone_name=body.timezone,
                    tags=body.tags,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except (TaskProviderError, ValueError) as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module="tasks",
                action="tasks.update_task",
                target_type="task_item",
                target_id=item["id"],
                status="ok",
                detail={"title": item["title"]},
            )
            return {"item": item}

        @router.post("/items/{item_id}/complete")
        async def post_complete_item(item_id: str) -> dict[str, Any]:
            principal = _req_tasks_scope("tasks:write")
            try:
                item = await self._complete_task_impl(principal=principal, item_id=item_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except TaskProviderError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module="tasks",
                action="tasks.complete_task",
                target_type="task_item",
                target_id=item["id"],
                status="ok",
                detail={"title": item["title"]},
            )
            return {"item": item}

        return router

    # --- MCP Tools & Resources ---

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef(
                module=self.name,
                name="list_projects",
                description="List active task projects/lists synced into Atrium.",
                parameters={
                    "type": "object",
                    "properties": {
                        "include_closed": {"type": "boolean", "default": False},
                    },
                },
                handler=self._tool_list_projects,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="list_today",
                description="List overdue and due-today tasks sorted by urgency and priority.",
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                        "include_upcoming": {"type": "boolean", "default": False},
                        "timezone": {"type": "string"},
                    },
                },
                handler=self._tool_list_today,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="find_tasks",
                description="Search synced tasks by text, project, status, priority, or due bucket.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "project": {"type": "string"},
                        "status": {"type": "string", "enum": ["open", "completed", "all"], "default": "open"},
                        "due": {
                            "type": "string",
                            "enum": ["overdue", "today", "upcoming", "none", "all"],
                            "default": "all",
                        },
                        "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                    },
                },
                handler=self._tool_find_tasks,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="create_task",
                description="Create a new task in the connected task provider (reversible, audited).",
                parameters={
                    "type": "object",
                    "required": ["title"],
                    "properties": {
                        "title": {"type": "string"},
                        "content": {"type": "string"},
                        "project": {"type": "string", "description": "Project name, ID, or 'inbox'."},
                        "account": {"type": "string"},
                        "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                        "due_at": {
                            "type": "string",
                            "description": "ISO date (YYYY-MM-DD) or ISO timestamp.",
                        },
                        "is_all_day": {"type": "boolean"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                },
                handler=self._tool_create_task,
                read_only=False,
                safe_write=True,
            ),
            ToolDef(
                module=self.name,
                name="update_task",
                description="Update title, notes, priority, or due date on an existing task (reversible, audited).",
                parameters={
                    "type": "object",
                    "required": ["item_id"],
                    "properties": {
                        "item_id": {"type": "string"},
                        "title": {"type": "string"},
                        "content": {"type": "string"},
                        "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                        "due_at": {"type": "string"},
                        "clear_due_at": {"type": "boolean", "default": False},
                        "is_all_day": {"type": "boolean"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                },
                handler=self._tool_update_task,
                read_only=False,
                safe_write=True,
            ),
            ToolDef(
                module=self.name,
                name="complete_task",
                description="Mark an existing task as completed in the connected task provider (reversible, audited).",
                parameters={
                    "type": "object",
                    "required": ["item_id"],
                    "properties": {
                        "item_id": {"type": "string"},
                    },
                },
                handler=self._tool_complete_task,
                read_only=False,
                safe_write=True,
            ),
            ToolDef(
                module=self.name,
                name="sync",
                description="Refresh projects and open tasks from the connected task provider immediately.",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                    },
                },
                handler=self._tool_sync,
                read_only=False,
                safe_write=True,
            ),
        ]

    def resources(self) -> list[ResourceDef]:
        return [
            ResourceDef(
                uri="atrium://tasks/today",
                name="Today & Overdue Tasks",
                description="Structured snapshot of overdue and due-today tasks for the authenticated user.",
                handler=self._resource_today,
            )
        ]

    def jobs(self) -> list[JobDef]:
        interval = self._settings.tasks_sync_interval_seconds
        return [
            JobDef(
                module=self.name,
                name="sync",
                handler=self._job_sync,
                description="Sync enabled task accounts (TickTick) into SQLite.",
                interval_seconds=interval if interval > 0 else None,
                run_on_startup=True,
            )
        ]

    async def _job_sync(self, ctx: JobContext) -> dict[str, Any]:
        payload = ctx.payload or {}
        user_id = payload.get("user_id")
        account = payload.get("account")
        return await self.sync_accounts(
            user_id=str(user_id) if user_id else None,
            account_label=str(account) if account else None,
        )

    async def _resource_today(self) -> dict[str, Any]:
        principal = require_scope("tasks:read")
        display_tz = await self._effective_timezone(principal.user_id)
        return await query_today_tasks(
            self._db,
            user_id=principal.user_id,
            display_tz=display_tz,
            limit=30,
        )

    async def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:read")
        projects = await self.list_projects(
            user_id=principal.user_id,
            include_closed=bool(args.get("include_closed", False)),
        )
        return {"count": len(projects), "projects": projects}

    async def _tool_list_today(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:read")
        display_tz = await self._effective_timezone(principal.user_id, args.get("timezone"))
        return await query_today_tasks(
            self._db,
            user_id=principal.user_id,
            display_tz=display_tz,
            limit=int(args.get("limit", 20)),
            include_upcoming=bool(args.get("include_upcoming", False)),
        )

    async def _tool_find_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:read")
        display_tz = await self._effective_timezone(principal.user_id)
        items = await self.find_items(
            user_id=principal.user_id,
            display_tz=display_tz,
            status=args.get("status", "open"),
            due=args.get("due", "all"),
            project=args.get("project"),
            priority=args.get("priority"),
            q=args.get("query"),
            limit=int(args.get("limit", 30)),
        )
        return {"count": len(items), "items": items}

    async def _tool_create_task(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:write")
        item = await self._create_task_impl(
            principal=principal,
            title=str(args["title"]),
            content=str(args.get("content") or ""),
            account_label=args.get("account"),
            project=args.get("project"),
            priority=args.get("priority"),
            due_at=args.get("due_at"),
            is_all_day=args.get("is_all_day"),
            tags=args.get("tags"),
        )
        return {"item": item}

    async def _tool_update_task(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:write")
        item = await self._update_task_impl(
            principal=principal,
            item_id=str(args["item_id"]),
            title=args.get("title"),
            content=args.get("content"),
            priority=args.get("priority"),
            due_at=args.get("due_at"),
            clear_due_at=bool(args.get("clear_due_at", False)),
            is_all_day=args.get("is_all_day"),
            tags=args.get("tags"),
        )
        return {"item": item}

    async def _tool_complete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:write")
        item = await self._complete_task_impl(
            principal=principal,
            item_id=str(args["item_id"]),
        )
        return {"item": item}

    async def _tool_sync(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_scope("tasks:write")
        return await self.sync_accounts(
            user_id=principal.user_id,
            account_label=args.get("account"),
        )
