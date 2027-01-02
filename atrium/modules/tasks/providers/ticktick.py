"""TickTick Open API v1 provider and optional OAuth 2.0 loopback flow."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx

from atrium.core.secrets import SecretStore
from atrium.modules.tasks.providers.base import (
    ExternalProject,
    ExternalTask,
    TaskPriority,
    TaskProviderError,
    TaskStatus,
)

logger = logging.getLogger(__name__)

TICKTICK_API_BASE = "https://api.ticktick.com/open/v1"
TICKTICK_OAUTH_AUTHORIZE_URL = "https://ticktick.com/oauth/authorize"
TICKTICK_OAUTH_TOKEN_URL = "https://ticktick.com/oauth/token"


def ticktick_priority_to_level(raw: int | None) -> TaskPriority:
    """Map TickTick numeric priority (0/1/3/5) to Atrium priority level."""
    val = int(raw or 0)
    if val >= 5:
        return "high"
    if val >= 3:
        return "medium"
    return "low"


def level_to_ticktick_priority(level: TaskPriority) -> int:
    """Map Atrium priority level to TickTick Open API numeric priority."""
    if level == "high":
        return 5
    if level == "medium":
        return 3
    return 1


def parse_ticktick_datetime(raw: str | None) -> str | None:
    """Parse a TickTick ISO timestamp (including +0000) into UTC ISO-8601."""
    if not raw or not isinstance(raw, str):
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
    return dt.astimezone(timezone.utc).isoformat()


def format_ticktick_datetime(raw: str, *, timezone_name: str = "UTC") -> str:
    """Format an ISO date or timestamp into TickTick's yyyy-MM-ddTHH:mm:ss+ZZZZ format."""
    cleaned = raw.strip()
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        tz = ZoneInfo(timezone_name)
        dt = datetime.fromisoformat(f"{cleaned}T00:00:00").replace(tzinfo=tz)
    else:
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(timezone_name))
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S+0000")


def _parse_task(raw: dict[str, Any], *, fallback_project_id: str) -> ExternalTask | None:
    ext_id = str(raw.get("id") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not ext_id or not title:
        return None

    ext_project_id = str(raw.get("projectId") or fallback_project_id or "inbox").strip()
    raw_priority = int(raw.get("priority") or 0)
    raw_status = int(raw.get("status") or 0)
    status: TaskStatus = "completed" if raw_status != 0 else "open"

    raw_tags = raw.get("tags")
    tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []

    raw_items = raw.get("items")
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for sub in raw_items:
            if isinstance(sub, dict):
                items.append(
                    {
                        "id": str(sub.get("id") or ""),
                        "title": str(sub.get("title") or ""),
                        "done": int(sub.get("status") or 0) != 0,
                        "sort_order": int(sub.get("sortOrder") or 0),
                    }
                )

    content = str(raw.get("content") or raw.get("desc") or "")
    return ExternalTask(
        external_id=ext_id,
        external_project_id=ext_project_id,
        title=title,
        content=content,
        priority=ticktick_priority_to_level(raw_priority),
        raw_priority=raw_priority,
        status=status,
        due_at=parse_ticktick_datetime(raw.get("dueDate")),
        start_at=parse_ticktick_datetime(raw.get("startDate")),
        is_all_day=bool(raw.get("isAllDay")),
        timezone=str(raw["timeZone"]).strip() if raw.get("timeZone") else None,
        tags=tags,
        items=items,
        sort_order=int(raw.get("sortOrder") or 0),
        completed_at=parse_ticktick_datetime(raw.get("completedTime")),
    )


class TickTickProvider:
    """TickTick Open API v1 client backed by Atrium's SecretStore."""

    provider_name = "ticktick"

    def __init__(
        self,
        *,
        secret_ref: str,
        secret_store: SecretStore,
        inbox_project_id: str | None = None,
        default_timezone: str = "UTC",
        timeout_seconds: float = 15.0,
        base_url: str = TICKTICK_API_BASE,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._secret_ref = secret_ref
        self._secret_store = secret_store
        self._inbox_project_id = (inbox_project_id or "").strip() or None
        self._default_timezone = default_timezone
        self._timeout_seconds = timeout_seconds
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    async def _token(self) -> str:
        token = await self._secret_store.get(self._secret_ref)
        if not token or not token.strip():
            raise TaskProviderError(
                f"TickTick API token not found at {self._secret_ref!r}. "
                "Store it in 1Password or run `uv run atrium tasks add-ticktick`."
            )
        return token.strip()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        token = await self._token()
        url = f"{self._base_url}/{path.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                resp = await client.request(method, url, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            raise TaskProviderError(f"TickTick network error on {method} {path}: {exc}") from exc

        if allow_404 and resp.status_code in (400, 404):
            return None
        if resp.status_code in (401, 403):
            raise TaskProviderError(
                f"TickTick authentication failed (HTTP {resp.status_code}). "
                "Update the token in 1Password or re-run `uv run atrium tasks add-ticktick`."
            )
        if resp.status_code >= 400:
            detail = resp.text[:240].strip()
            raise TaskProviderError(f"TickTick API error (HTTP {resp.status_code}) on {path}: {detail}")
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError as exc:
            raise TaskProviderError(f"TickTick returned invalid JSON on {path}: {exc}") from exc

    async def list_projects(self) -> list[ExternalProject]:
        payload = await self._request("GET", "/project")
        if not isinstance(payload, list):
            return []
        projects: list[ExternalProject] = []
        for row in payload:
            if not isinstance(row, dict):
                continue
            ext_id = str(row.get("id") or "").strip()
            name = str(row.get("name") or "").strip()
            if not ext_id or not name:
                continue
            projects.append(
                ExternalProject(
                    external_id=ext_id,
                    name=name,
                    color=str(row["color"]).strip() if row.get("color") else None,
                    closed=bool(row.get("closed")),
                    sort_order=int(row.get("sortOrder") or 0),
                )
            )
        return projects

    async def _fetch_project_tasks(self, external_project_id: str, *, allow_missing: bool = False) -> list[ExternalTask]:
        payload = await self._request(
            "GET",
            f"/project/{external_project_id}/data",
            allow_404=allow_missing,
        )
        if not isinstance(payload, dict):
            return []
        raw_tasks = payload.get("tasks")
        if not isinstance(raw_tasks, list):
            return []
        out: list[ExternalTask] = []
        for row in raw_tasks:
            if not isinstance(row, dict):
                continue
            parsed = _parse_task(row, fallback_project_id=external_project_id)
            if parsed is not None and parsed.status == "open":
                out.append(parsed)
        return out

    async def list_open_tasks(self, projects: list[ExternalProject]) -> list[ExternalTask]:
        seen_ids: set[str] = set()
        tasks: list[ExternalTask] = []

        # Fetch Inbox first (configured internal ID or literal "inbox" alias).
        inbox_target = self._inbox_project_id or "inbox"
        inbox_tasks = await self._fetch_project_tasks(inbox_target, allow_missing=True)
        if not inbox_tasks and inbox_target == "inbox":
            logger.debug("TickTick Inbox alias returned no tasks or is unavailable on this account.")
        for task in inbox_tasks:
            if task.external_id not in seen_ids:
                seen_ids.add(task.external_id)
                tasks.append(task)

        # Fetch tasks from every active (non-closed) project.
        for proj in projects:
            if proj.closed:
                continue
            if proj.external_id == inbox_target:
                continue
            proj_tasks = await self._fetch_project_tasks(proj.external_id, allow_missing=True)
            for task in proj_tasks:
                if task.external_id not in seen_ids:
                    seen_ids.add(task.external_id)
                    tasks.append(task)

        return tasks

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
        tz_name = timezone_name or self._default_timezone
        body: dict[str, Any] = {"title": title.strip()}
        target_project = (external_project_id or "").strip() or self._inbox_project_id
        if target_project and target_project != "inbox":
            body["projectId"] = target_project
        if content:
            body["content"] = content
        if priority is not None:
            body["priority"] = level_to_ticktick_priority(priority)
        if due_at:
            is_date_only = len(due_at.strip()) == 10
            body["dueDate"] = format_ticktick_datetime(due_at, timezone_name=tz_name)
            body["timeZone"] = tz_name
            body["isAllDay"] = True if is_all_day is None and is_date_only else bool(is_all_day)
        if tags:
            body["tags"] = [t.strip() for t in tags if t.strip()]

        payload = await self._request("POST", "/task", json_body=body)
        if not isinstance(payload, dict):
            raise TaskProviderError("TickTick create_task returned an empty response.")
        parsed = _parse_task(payload, fallback_project_id=target_project or "inbox")
        if parsed is None:
            raise TaskProviderError("TickTick create_task response lacked required id or title.")
        return parsed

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
        tz_name = timezone_name or self._default_timezone
        body: dict[str, Any] = {
            "id": external_id,
            "projectId": external_project_id,
        }
        if title is not None:
            body["title"] = title.strip()
        if content is not None:
            body["content"] = content
        if priority is not None:
            body["priority"] = level_to_ticktick_priority(priority)
        if clear_due_at:
            body["dueDate"] = None
            body["startDate"] = None
        elif due_at is not None:
            is_date_only = len(due_at.strip()) == 10
            body["dueDate"] = format_ticktick_datetime(due_at, timezone_name=tz_name)
            body["timeZone"] = tz_name
            if is_all_day is not None or is_date_only:
                body["isAllDay"] = True if is_all_day is None and is_date_only else bool(is_all_day)
        if tags is not None:
            body["tags"] = [t.strip() for t in tags if t.strip()]

        payload = await self._request("POST", f"/task/{external_id}", json_body=body)
        if not isinstance(payload, dict):
            raise TaskProviderError("TickTick update_task returned an empty response.")
        parsed = _parse_task(payload, fallback_project_id=external_project_id)
        if parsed is None:
            raise TaskProviderError("TickTick update_task response lacked required id or title.")
        return parsed

    async def complete_task(self, *, external_project_id: str, external_id: str) -> None:
        await self._request("POST", f"/project/{external_project_id}/task/{external_id}/complete")


async def run_ticktick_oauth_flow(
    *,
    client_id: str,
    client_secret: str,
    redirect_port: int = 8765,
    scope: str = "tasks:read tasks:write",
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Run a local loopback OAuth 2.0 flow to obtain a TickTick access token."""
    state = secrets.token_urlsafe(16)
    redirect_uri = f"http://127.0.0.1:{redirect_port}/callback"
    auth_url = (
        f"{TICKTICK_OAUTH_AUTHORIZE_URL}?"
        + urlencode(
            {
                "client_id": client_id,
                "scope": scope,
                "state": state,
                "redirect_uri": redirect_uri,
                "response_type": "code",
            }
        )
    )

    loop = asyncio.get_running_loop()
    code_future: asyncio.Future[str] = loop.create_future()

    async def _handle_callback(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_req = await asyncio.wait_for(reader.read(4096), timeout=5.0)
            first_line = raw_req.decode("utf-8", errors="replace").splitlines()[0]
            parts = first_line.split(" ")
            target = parts[1] if len(parts) >= 2 else "/"
            parsed = urlparse(target)
            query = parse_qs(parsed.query)
            err = (query.get("error") or [""])[0]
            got_state = (query.get("state") or [""])[0]
            code = (query.get("code") or [""])[0]

            if err:
                body = f"TickTick authorization failed: {err}. You can close this tab."
                if not code_future.done():
                    code_future.set_exception(TaskProviderError(f"TickTick OAuth error: {err}"))
            elif got_state != state or not code:
                body = "Invalid OAuth callback state or missing code. You can close this tab."
                if not code_future.done():
                    code_future.set_exception(TaskProviderError("TickTick OAuth state mismatch or missing code."))
            else:
                body = "TickTick authorized for Atrium. You can close this tab."
                if not code_future.done():
                    code_future.set_result(code)

            response = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(body.encode('utf-8'))}\r\n"
                "Connection: close\r\n\r\n"
                f"{body}"
            )
            writer.write(response.encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_handle_callback, host="127.0.0.1", port=redirect_port)
    print("\nOpen this URL in your browser to authorize TickTick:")
    print(f"  {auth_url}")
    print(f"Waiting for callback on {redirect_uri} ...\n")

    try:
        code = await asyncio.wait_for(code_future, timeout=timeout_seconds)
    finally:
        server.close()
        await server.wait_closed()

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            TICKTICK_OAUTH_TOKEN_URL,
            auth=(client_id, client_secret),
            data={
                "code": code,
                "grant_type": "authorization_code",
                "scope": scope,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
    if resp.status_code >= 400:
        raise TaskProviderError(
            f"TickTick OAuth token exchange failed (HTTP {resp.status_code}): {resp.text[:240]}"
        )
    payload = resp.json()
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise TaskProviderError("TickTick OAuth response did not include access_token.")
    return payload
