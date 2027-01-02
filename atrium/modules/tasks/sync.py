"""SQLite synchronization and timezone-aware due-date queries for Tasks."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from atrium.core.db import Database, new_id, utc_now_iso
from atrium.modules.tasks.providers.base import ExternalTask, TaskProvider

logger = logging.getLogger(__name__)

_PRIORITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2}
_BUCKET_RANK: dict[str, int] = {"overdue": 0, "today": 1, "upcoming": 2, "none": 3}


def _safe_zoneinfo(name: str | None, fallback: str = "UTC") -> ZoneInfo:
    for candidate in (name, fallback, "UTC"):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            continue
    return ZoneInfo("UTC")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def classify_due_bucket(
    due_at: str | None,
    *,
    is_all_day: bool,
    task_tz: str | None,
    display_tz: str,
    now_utc: datetime | None = None,
) -> tuple[str, bool]:
    """Classify an open task as overdue, today, upcoming, or none."""
    due_dt = _parse_iso_utc(due_at)
    if due_dt is None:
        return ("none", False)

    ref_utc = now_utc or datetime.now(timezone.utc)
    display_zone = _safe_zoneinfo(display_tz)
    now_local = ref_utc.astimezone(display_zone)
    today_date = now_local.date()

    # For all-day tasks, convert using the task's stored timezone when available
    # so midnight-anchored timestamps land on the intended local calendar day.
    due_zone = _safe_zoneinfo(task_tz, fallback=display_tz) if is_all_day else display_zone
    due_local = due_dt.astimezone(due_zone)
    due_date = due_local.date()

    if is_all_day:
        if due_date < today_date:
            return ("overdue", True)
        if due_date == today_date:
            return ("today", False)
        return ("upcoming", False)

    if due_local < now_local:
        return ("overdue", True)
    if due_date == today_date:
        return ("today", False)
    return ("upcoming", False)


async def upsert_task_item(
    db: Database,
    *,
    user_id: str,
    account_id: str,
    project_id_map: dict[str, str],
    task: ExternalTask,
    synced_at: str,
) -> dict[str, Any]:
    """Insert or update one synced task row while keeping its local ID stable."""
    project_id = project_id_map.get(task.external_project_id)
    tags_json = json.dumps(task.tags, ensure_ascii=False)
    items_json = json.dumps(task.items, ensure_ascii=False)

    existing = await db.fetchone(
        "SELECT id FROM task_items WHERE account_id = ? AND external_id = ?",
        (account_id, task.external_id),
    )
    if existing is None:
        item_id = new_id()
        await db.execute(
            """
            INSERT INTO task_items (
                id, user_id, account_id, project_id, external_id, external_project_id,
                title, content, priority, raw_priority, status, due_at, start_at,
                is_all_day, timezone, tags_json, items_json, sort_order,
                completed_at, synced_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                user_id,
                account_id,
                project_id,
                task.external_id,
                task.external_project_id,
                task.title,
                task.content,
                task.priority,
                task.raw_priority,
                task.status,
                task.due_at,
                task.start_at,
                1 if task.is_all_day else 0,
                task.timezone,
                tags_json,
                items_json,
                task.sort_order,
                task.completed_at,
                synced_at,
                synced_at,
            ),
        )
    else:
        item_id = str(existing["id"])
        await db.execute(
            """
            UPDATE task_items
            SET project_id = ?, external_project_id = ?, title = ?, content = ?,
                priority = ?, raw_priority = ?, status = ?, due_at = ?, start_at = ?,
                is_all_day = ?, timezone = ?, tags_json = ?, items_json = ?,
                sort_order = ?, completed_at = ?, synced_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                project_id,
                task.external_project_id,
                task.title,
                task.content,
                task.priority,
                task.raw_priority,
                task.status,
                task.due_at,
                task.start_at,
                1 if task.is_all_day else 0,
                task.timezone,
                tags_json,
                items_json,
                task.sort_order,
                task.completed_at,
                synced_at,
                synced_at,
                item_id,
            ),
        )
    row = await db.fetchone("SELECT * FROM task_items WHERE id = ?", (item_id,))
    assert row is not None
    return row


async def sync_task_account(
    db: Database,
    *,
    account: dict[str, Any],
    provider: TaskProvider,
) -> dict[str, Any]:
    """Sync one task account's projects and open tasks into SQLite."""
    now = utc_now_iso()
    account_id = str(account["id"])
    user_id = str(account["user_id"])

    try:
        projects = await provider.list_projects()
        project_id_map: dict[str, str] = {}

        for proj in projects:
            existing = await db.fetchone(
                "SELECT id FROM task_projects WHERE account_id = ? AND external_id = ?",
                (account_id, proj.external_id),
            )
            if existing is None:
                proj_id = new_id()
                await db.execute(
                    """
                    INSERT INTO task_projects (
                        id, user_id, account_id, external_id, name, color, closed, sort_order, synced_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        proj_id,
                        user_id,
                        account_id,
                        proj.external_id,
                        proj.name,
                        proj.color,
                        1 if proj.closed else 0,
                        proj.sort_order,
                        now,
                    ),
                )
            else:
                proj_id = str(existing["id"])
                await db.execute(
                    """
                    UPDATE task_projects
                    SET name = ?, color = ?, closed = ?, sort_order = ?, synced_at = ?
                    WHERE id = ?
                    """,
                    (proj.name, proj.color, 1 if proj.closed else 0, proj.sort_order, now, proj_id),
                )
            project_id_map[proj.external_id] = proj_id

        open_tasks = await provider.list_open_tasks(projects)
        seen_external_ids: set[str] = set()
        for task in open_tasks:
            seen_external_ids.add(task.external_id)
            await upsert_task_item(
                db,
                user_id=user_id,
                account_id=account_id,
                project_id_map=project_id_map,
                task=task,
                synced_at=now,
            )

        # Mark previously open cached tasks that disappeared from the active set as completed.
        existing_open = await db.fetchall(
            "SELECT id, external_id FROM task_items WHERE account_id = ? AND status = 'open'",
            (account_id,),
        )
        reconciled_completed = 0
        for row in existing_open:
            if row["external_id"] not in seen_external_ids:
                await db.execute(
                    """
                    UPDATE task_items
                    SET status = 'completed',
                        completed_at = COALESCE(completed_at, ?),
                        synced_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, now, row["id"]),
                )
                reconciled_completed += 1

        await db.execute(
            "UPDATE task_accounts SET last_synced_at = ?, last_error = NULL, updated_at = ? WHERE id = ?",
            (now, now, account_id),
        )
        return {
            "account": account["label"],
            "provider": account["provider"],
            "status": "ok",
            "projects_synced": len(projects),
            "open_tasks": len(open_tasks),
            "reconciled_completed": reconciled_completed,
            "synced_at": now,
        }
    except Exception as exc:
        err = str(exc)
        await db.execute(
            "UPDATE task_accounts SET last_error = ?, updated_at = ? WHERE id = ?",
            (err[:500], now, account_id),
        )
        logger.warning("Task sync failed for account %r: %s", account["label"], err)
        raise


def format_task_row(
    row: dict[str, Any],
    *,
    display_tz: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Convert a joined task_items SQLite row into the API/MCP/Slate dict."""
    try:
        tags = json.loads(row.get("tags_json") or "[]")
        if not isinstance(tags, list):
            tags = []
    except json.JSONDecodeError:
        tags = []

    try:
        subitems = json.loads(row.get("items_json") or "[]")
        if not isinstance(subitems, list):
            subitems = []
    except json.JSONDecodeError:
        subitems = []

    is_done = row["status"] == "completed"
    is_all_day = bool(row.get("is_all_day"))
    if is_done:
        bucket, is_overdue = ("completed", False)
    else:
        bucket, is_overdue = classify_due_bucket(
            row.get("due_at"),
            is_all_day=is_all_day,
            task_tz=row.get("timezone"),
            display_tz=display_tz,
            now_utc=now_utc,
        )

    project_name = row.get("project_name")
    ext_proj = str(row.get("external_project_id") or "")
    if not project_name and ext_proj.lower().startswith("inbox"):
        project_name = "Inbox"

    return {
        "id": row["id"],
        "external_id": row["external_id"],
        "account": row.get("account_label") or "",
        "provider": row.get("account_provider") or "",
        "project_id": row.get("project_id"),
        "external_project_id": ext_proj,
        "project_name": project_name or "",
        "text": row["title"],
        "title": row["title"],
        "content": row.get("content") or "",
        "done": is_done,
        "status": row["status"],
        "priority": row["priority"],
        "overdue": is_overdue,
        "due_bucket": bucket,
        "due_at": row.get("due_at"),
        "start_at": row.get("start_at"),
        "is_all_day": is_all_day,
        "timezone": row.get("timezone"),
        "tags": tags,
        "items": subitems,
        "sort_order": int(row.get("sort_order") or 0),
        "updated_at": row.get("updated_at"),
    }


async def query_today_tasks(
    db: Database,
    *,
    user_id: str,
    display_tz: str,
    limit: int = 20,
    include_upcoming: bool = False,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build the `/v1/tasks/today` snapshot consumed by Slate and MCP."""
    accounts = await db.fetchall(
        """
        SELECT id, label, provider, last_synced_at, last_error
        FROM task_accounts
        WHERE user_id = ? AND enabled = 1
        ORDER BY created_at ASC
        """,
        (user_id,),
    )
    rows = await db.fetchall(
        """
        SELECT t.*, p.name AS project_name, a.label AS account_label, a.provider AS account_provider
        FROM task_items t
        JOIN task_accounts a ON a.id = t.account_id
        LEFT JOIN task_projects p ON p.id = t.project_id
        WHERE t.user_id = ? AND a.enabled = 1 AND t.status = 'open'
        """,
        (user_id,),
    )

    formatted = [format_task_row(r, display_tz=display_tz, now_utc=now_utc) for r in rows]
    overdue_count = sum(1 for item in formatted if item["due_bucket"] == "overdue")
    today_count = sum(1 for item in formatted if item["due_bucket"] == "today")
    allowed = {"overdue", "today", "upcoming"} if include_upcoming else {"overdue", "today"}

    selected = [item for item in formatted if item["due_bucket"] in allowed]
    selected.sort(
        key=lambda item: (
            _BUCKET_RANK.get(item["due_bucket"], 9),
            _PRIORITY_RANK.get(item["priority"], 9),
            item["due_at"] or "9999-12-31T23:59:59+00:00",
            item["sort_order"],
            item["title"].lower(),
        )
    )

    synced_times = [a["last_synced_at"] for a in accounts if a.get("last_synced_at")]
    updated_at = max(synced_times) if synced_times else utc_now_iso()
    primary_provider = accounts[0]["provider"] if accounts else "none"

    return {
        "provider": primary_provider,
        "updatedAt": updated_at,
        "timezone": display_tz,
        "accounts_count": len(accounts),
        "counts": {
            "overdue": overdue_count,
            "today": today_count,
            "total_open": len(formatted),
        },
        "items": selected[: max(1, limit)],
    }
