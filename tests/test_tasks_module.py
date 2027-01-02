"""Tests for Atrium Pillar #2 (Tasks module, TickTick provider, scopes, tenancy, and MCP)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from atrium.core.auth import ADMIN_USER_ID, create_user_token
from atrium.core.db import new_id, utc_now_iso
from atrium.core.secrets import EnvSecretStore
from atrium.modules.tasks.module import add_task_account
from atrium.modules.tasks.providers.base import (
    ExternalProject,
    ExternalTask,
    TaskPriority,
    TaskProviderError,
)
from atrium.modules.tasks.providers.ticktick import (
    TickTickProvider,
    format_ticktick_datetime,
    parse_ticktick_datetime,
    ticktick_priority_to_level,
)
from atrium.modules.tasks.sync import classify_due_bucket
from tests.conftest import AUTH_HEADERS, make_settings


class FakeTaskProvider:
    """In-memory deterministic TaskProvider for REST, sync, tenancy, and MCP tests."""

    provider_name = "ticktick"

    def __init__(
        self,
        *,
        projects: list[ExternalProject] | None = None,
        tasks: list[ExternalTask] | None = None,
    ) -> None:
        self.projects: list[ExternalProject] = list(projects or [])
        self.tasks: dict[str, ExternalTask] = {t.external_id: t for t in (tasks or [])}
        self.completed_calls: list[tuple[str, str]] = []
        self._seq = 0

    async def list_projects(self) -> list[ExternalProject]:
        return list(self.projects)

    async def list_open_tasks(self, projects: list[ExternalProject]) -> list[ExternalTask]:
        return [t for t in self.tasks.values() if t.status == "open"]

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
        self._seq += 1
        ext_id = f"ext_new_{self._seq}"
        proj_id = external_project_id or "inbox"
        prio = priority or "low"
        raw_prio = {"high": 5, "medium": 3, "low": 1}[prio]
        norm_due = due_at
        all_day = bool(is_all_day)
        if due_at and len(due_at.strip()) == 10:
            tz = ZoneInfo(timezone_name or "Asia/Hong_Kong")
            norm_due = (
                datetime.fromisoformat(f"{due_at.strip()}T00:00:00")
                .replace(tzinfo=tz)
                .astimezone(timezone.utc)
                .isoformat()
            )
            all_day = True if is_all_day is None else bool(is_all_day)
        task = ExternalTask(
            external_id=ext_id,
            external_project_id=proj_id,
            title=title,
            content=content,
            priority=prio,
            raw_priority=raw_prio,
            status="open",
            due_at=norm_due,
            is_all_day=all_day,
            timezone=timezone_name or "Asia/Hong_Kong",
            tags=list(tags or []),
        )
        self.tasks[ext_id] = task
        return task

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
        cur = self.tasks[external_id]
        new_prio = priority if priority is not None else cur.priority
        new_due = None if clear_due_at else (due_at if due_at is not None else cur.due_at)
        updated = ExternalTask(
            external_id=cur.external_id,
            external_project_id=external_project_id,
            title=title if title is not None else cur.title,
            content=content if content is not None else cur.content,
            priority=new_prio,
            raw_priority={"high": 5, "medium": 3, "low": 1}[new_prio],
            status=cur.status,
            due_at=new_due,
            start_at=cur.start_at,
            is_all_day=is_all_day if is_all_day is not None else cur.is_all_day,
            timezone=timezone_name or cur.timezone,
            tags=list(tags) if tags is not None else list(cur.tags),
            items=list(cur.items),
            sort_order=cur.sort_order,
        )
        self.tasks[external_id] = updated
        return updated

    async def complete_task(self, *, external_project_id: str, external_id: str) -> None:
        self.completed_calls.append((external_project_id, external_id))
        cur = self.tasks.get(external_id)
        if cur is not None:
            self.tasks[external_id] = ExternalTask(
                external_id=cur.external_id,
                external_project_id=cur.external_project_id,
                title=cur.title,
                content=cur.content,
                priority=cur.priority,
                raw_priority=cur.raw_priority,
                status="completed",
                due_at=cur.due_at,
                is_all_day=cur.is_all_day,
                timezone=cur.timezone,
                completed_at=utc_now_iso(),
            )


def _hkt_all_day_utc(day_offset: int, tz_name: str = "Asia/Hong_Kong") -> str:
    tz = ZoneInfo(tz_name)
    local_day = datetime.now(tz).date() + timedelta(days=day_offset)
    dt = datetime(local_day.year, local_day.month, local_day.day, 0, 0, 0, tzinfo=tz)
    return dt.astimezone(timezone.utc).isoformat()


def test_ticktick_priority_and_datetime_helpers():
    assert ticktick_priority_to_level(5) == "high"
    assert ticktick_priority_to_level(3) == "medium"
    assert ticktick_priority_to_level(1) == "low"
    assert ticktick_priority_to_level(0) == "low"

    assert parse_ticktick_datetime("2027-01-01T16:00:00.000+0000") == "2027-01-01T16:00:00+00:00"
    assert format_ticktick_datetime("2027-01-02", timezone_name="Asia/Hong_Kong") == "2027-01-01T16:00:00+0000"


def test_classify_due_bucket_timezone_aware():
    # 2027-01-02 10:00 HKT == 2027-01-02 02:00 UTC
    now_utc = datetime(2027, 1, 2, 2, 0, 0, tzinfo=timezone.utc)

    # All-day task due 2027-01-02 HKT is stored as 2027-01-01T16:00:00Z
    assert classify_due_bucket(
        "2027-01-01T16:00:00+00:00",
        is_all_day=True,
        task_tz="Asia/Hong_Kong",
        display_tz="Asia/Hong_Kong",
        now_utc=now_utc,
    ) == ("today", False)

    # All-day task due 2027-01-01 HKT -> overdue
    assert classify_due_bucket(
        "2026-12-31T16:00:00+00:00",
        is_all_day=True,
        task_tz="Asia/Hong_Kong",
        display_tz="Asia/Hong_Kong",
        now_utc=now_utc,
    ) == ("overdue", True)

    # Timed task earlier today (08:30 HKT = 00:30 UTC) -> overdue
    assert classify_due_bucket(
        "2027-01-02T00:30:00+00:00",
        is_all_day=False,
        task_tz="Asia/Hong_Kong",
        display_tz="Asia/Hong_Kong",
        now_utc=now_utc,
    ) == ("overdue", True)

    # Timed task later today (17:00 HKT = 09:00 UTC) -> today
    assert classify_due_bucket(
        "2027-01-02T09:00:00+00:00",
        is_all_day=False,
        task_tz="Asia/Hong_Kong",
        display_tz="Asia/Hong_Kong",
        now_utc=now_utc,
    ) == ("today", False)

    # Future task -> upcoming
    assert classify_due_bucket(
        "2027-01-05T16:00:00+00:00",
        is_all_day=True,
        task_tz="Asia/Hong_Kong",
        display_tz="Asia/Hong_Kong",
        now_utc=now_utc,
    ) == ("upcoming", False)

    # Undated -> none
    assert classify_due_bucket(
        None,
        is_all_day=False,
        task_tz=None,
        display_tz="Asia/Hong_Kong",
        now_utc=now_utc,
    ) == ("none", False)


@pytest.mark.asyncio
async def test_ticktick_provider_http_roundtrip_and_inbox_fallback():
    store = EnvSecretStore(initial={"op://Atrium/Tasks - ticktick/token": "tt_secret_123"})
    calls: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer tt_secret_123"
        calls.append((request.method, request.url.path))
        path = request.url.path

        if request.method == "GET" and path == "/open/v1/project":
            return httpx.Response(
                200,
                json=[
                    {"id": "p_work", "name": "Work", "color": "#111111", "closed": False, "sortOrder": 1},
                    {"id": "p_arch", "name": "Archived", "closed": True, "sortOrder": 2},
                ],
            )
        if request.method == "GET" and path == "/open/v1/project/inbox/data":
            # Simulate account where literal "inbox" alias returns 404.
            return httpx.Response(404, json={"errorMessage": "Not found"})
        if request.method == "GET" and path == "/open/v1/project/p_work/data":
            return httpx.Response(
                200,
                json={
                    "tasks": [
                        {
                            "id": "t_1",
                            "projectId": "p_work",
                            "title": "Ship Atrium Tasks",
                            "content": "Wire Slate",
                            "priority": 5,
                            "status": 0,
                            "dueDate": "2027-01-01T16:00:00.000+0000",
                            "isAllDay": True,
                            "timeZone": "Asia/Hong_Kong",
                            "tags": ["atrium"],
                            "items": [{"id": "s1", "title": "Write tests", "status": 0}],
                        },
                        {
                            "id": "t_done",
                            "projectId": "p_work",
                            "title": "Already finished",
                            "priority": 1,
                            "status": 2,
                        },
                    ]
                },
            )
        if request.method == "POST" and path == "/open/v1/task":
            body = json.loads(request.content.decode("utf-8"))
            assert body["title"] == "Buy coffee"
            assert body["priority"] == 3
            return httpx.Response(
                200,
                json={
                    "id": "t_new",
                    "projectId": body.get("projectId", "inbox"),
                    "title": body["title"],
                    "priority": body["priority"],
                    "status": 0,
                },
            )
        if request.method == "POST" and path == "/open/v1/project/p_work/task/t_1/complete":
            return httpx.Response(200, content=b"")
        return httpx.Response(404, json={"error": path})

    provider = TickTickProvider(
        secret_ref="op://Atrium/Tasks - ticktick/token",
        secret_store=store,
        transport=httpx.MockTransport(handler),
    )

    projects = await provider.list_projects()
    assert [p.external_id for p in projects] == ["p_work", "p_arch"]

    tasks = await provider.list_open_tasks(projects)
    assert len(tasks) == 1
    assert tasks[0].external_id == "t_1"
    assert tasks[0].priority == "high"
    assert tasks[0].tags == ["atrium"]
    assert tasks[0].items == [{"id": "s1", "title": "Write tests", "done": False, "sort_order": 0}]
    # Closed project must not be fetched.
    assert ("GET", "/open/v1/project/p_arch/data") not in calls

    created = await provider.create_task(title="Buy coffee", priority="medium")
    assert created.external_id == "t_new"
    assert created.priority == "medium"

    await provider.complete_task(external_project_id="p_work", external_id="t_1")
    assert ("POST", "/open/v1/project/p_work/task/t_1/complete") in calls


@pytest.mark.asyncio
async def test_ticktick_provider_401_raises_clear_error():
    store = EnvSecretStore(initial={"op://Atrium/Tasks - ticktick/token": "expired"})
    transport = httpx.MockTransport(lambda _req: httpx.Response(401, json={"error": "unauthorized"}))
    provider = TickTickProvider(
        secret_ref="op://Atrium/Tasks - ticktick/token",
        secret_store=store,
        transport=transport,
    )
    with pytest.raises(TaskProviderError, match="authentication failed"):
        await provider.list_projects()


@pytest.mark.asyncio
async def test_tasks_rest_sync_reconcile_writes_and_mcp(make_client, tmp_path):
    fake = FakeTaskProvider(
        projects=[ExternalProject(external_id="p_work", name="Work", sort_order=1)],
        tasks=[
            ExternalTask(
                external_id="t_ovd",
                external_project_id="p_work",
                title="Pay electric bill",
                priority="medium",
                raw_priority=3,
                due_at=_hkt_all_day_utc(-1),
                is_all_day=True,
                timezone="Asia/Hong_Kong",
            ),
            ExternalTask(
                external_id="t_today_hi",
                external_project_id="p_work",
                title="Review PR",
                priority="high",
                raw_priority=5,
                due_at=_hkt_all_day_utc(0),
                is_all_day=True,
                timezone="Asia/Hong_Kong",
            ),
            ExternalTask(
                external_id="t_today_lo",
                external_project_id="inbox",
                title="Water plants",
                priority="low",
                raw_priority=1,
                due_at=_hkt_all_day_utc(0),
                is_all_day=True,
                timezone="Asia/Hong_Kong",
            ),
            ExternalTask(
                external_id="t_future",
                external_project_id="p_work",
                title="Book flights",
                priority="high",
                raw_priority=5,
                due_at=_hkt_all_day_utc(5),
                is_all_day=True,
                timezone="Asia/Hong_Kong",
            ),
            ExternalTask(
                external_id="t_undated",
                external_project_id="inbox",
                title="Someday idea",
                priority="high",
                raw_priority=5,
                due_at=None,
            ),
        ],
    )

    cfg = make_settings(tmp_path, tasks_default_timezone="Asia/Hong_Kong")
    client, app = await make_client(
        settings=cfg,
        task_provider_factory=lambda _acc, _store, _settings: fake,
    )
    await add_task_account(
        app.state.db,
        user_id=ADMIN_USER_ID,
        label="ticktick",
        provider="ticktick",
        secret_ref="op://Atrium/Tasks - ticktick/token",
        config={"timezone": "Asia/Hong_Kong"},
    )

    # 1. Sync via REST
    sync_resp = await client.post("/v1/tasks/sync", headers=AUTH_HEADERS)
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["synced_count"] == 1
    assert sync_data["results"][0]["open_tasks"] == 5

    # 2. /v1/tasks/today returns only overdue + today (sorted overdue first, then priority)
    today_resp = await client.get("/v1/tasks/today", headers=AUTH_HEADERS)
    assert today_resp.status_code == 200
    today = today_resp.json()
    assert today["provider"] == "ticktick"
    assert today["counts"] == {"overdue": 1, "today": 2, "total_open": 5}
    assert [i["text"] for i in today["items"]] == [
        "Pay electric bill",
        "Review PR",
        "Water plants",
    ]
    assert today["items"][0]["overdue"] is True
    assert today["items"][1]["overdue"] is False
    assert today["items"][2]["project_name"] == "Inbox"

    # 3. Create, update, and complete via REST
    create_resp = await client.post(
        "/v1/tasks/items",
        headers=AUTH_HEADERS,
        json={
            "title": "Draft release notes",
            "project": "Work",
            "priority": "high",
            "due_at": datetime.now(ZoneInfo("Asia/Hong_Kong")).date().isoformat(),
        },
    )
    assert create_resp.status_code == 201
    created_item = create_resp.json()["item"]
    assert created_item["project_name"] == "Work"
    assert created_item["priority"] == "high"

    patch_resp = await client.patch(
        f"/v1/tasks/items/{created_item['id']}",
        headers=AUTH_HEADERS,
        json={"title": "Publish release notes", "priority": "medium"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["item"]["title"] == "Publish release notes"

    comp_resp = await client.post(
        f"/v1/tasks/items/{created_item['id']}/complete",
        headers=AUTH_HEADERS,
    )
    assert comp_resp.status_code == 200
    assert comp_resp.json()["item"]["done"] is True

    # 4. External completion reconciles on next sync
    del fake.tasks["t_ovd"]
    resync = await client.post("/v1/tasks/sync", headers=AUTH_HEADERS)
    assert resync.status_code == 200
    assert resync.json()["results"][0]["reconciled_completed"] == 1
    today_after = (await client.get("/v1/tasks/today", headers=AUTH_HEADERS)).json()
    assert [i["text"] for i in today_after["items"]] == ["Review PR", "Water plants"]

    # 5. MCP resource & tools work end-to-end
    mcp_headers = {
        **AUTH_HEADERS,
        "Accept": "application/json, text/event-stream",
    }
    res_resp = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "resources/read",
            "params": {"uri": "atrium://tasks/today"},
        },
    )
    assert res_resp.status_code == 200
    resource_text = res_resp.json()["result"]["contents"][0]["text"]
    resource_json = json.loads(resource_text)
    assert resource_json["provider"] == "ticktick"
    assert len(resource_json["items"]) == 2

    tool_resp = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "tasks.list_today", "arguments": {"limit": 5}},
        },
    )
    assert tool_resp.status_code == 200
    tool_result = json.loads(tool_resp.json()["result"]["content"][0]["text"])
    assert len(tool_result["items"]) == 2


@pytest.mark.asyncio
async def test_tasks_scope_enforcement_and_tenancy_isolation(make_client, tmp_path):
    fake = FakeTaskProvider(
        projects=[ExternalProject(external_id="p1", name="Personal")],
        tasks=[
            ExternalTask(
                external_id="t_admin",
                external_project_id="p1",
                title="Admin secret task",
                priority="high",
                raw_priority=5,
                due_at=_hkt_all_day_utc(0),
                is_all_day=True,
                timezone="Asia/Hong_Kong",
            )
        ],
    )
    client, app = await make_client(
        settings=make_settings(tmp_path),
        task_provider_factory=lambda _acc, _store, _settings: fake,
    )
    await add_task_account(
        app.state.db,
        user_id=ADMIN_USER_ID,
        label="ticktick",
        provider="ticktick",
        secret_ref="op://Atrium/Tasks - ticktick/token",
    )
    assert (await client.post("/v1/tasks/sync", headers=AUTH_HEADERS)).status_code == 200

    # Mail-only PAT cannot read tasks
    _, mail_only_tok = await create_user_token(
        app.state.db,
        user_id=ADMIN_USER_ID,
        name="mail-only",
        scopes=["mail:read"],
    )
    r_denied = await client.get(
        "/v1/tasks/today",
        headers={"Authorization": f"Bearer {mail_only_tok}"},
    )
    assert r_denied.status_code == 403

    # Read-only tasks PAT can read /today (Slate use case) but cannot write or sync
    _, slate_tok = await create_user_token(
        app.state.db,
        user_id=ADMIN_USER_ID,
        name="slate-readonly",
        scopes=["mail:read", "tasks:read"],
    )
    r_ok = await client.get(
        "/v1/tasks/today",
        headers={"Authorization": f"Bearer {slate_tok}"},
    )
    assert r_ok.status_code == 200
    assert len(r_ok.json()["items"]) == 1

    r_write_denied = await client.post(
        "/v1/tasks/items",
        headers={"Authorization": f"Bearer {slate_tok}"},
        json={"title": "Should fail"},
    )
    assert r_write_denied.status_code == 403

    # Second user cannot see Admin's tasks
    bob_id = new_id()
    await app.state.db.execute(
        """
        INSERT INTO users (id, slug, email, display_name, role, active, created_at)
        VALUES (?, 'bob', 'bob@example.com', 'Bob', 'member', 1, ?)
        """,
        (bob_id, utc_now_iso()),
    )
    _, bob_tok = await create_user_token(
        app.state.db,
        user_id=bob_id,
        name="bob-pat",
        scopes=["tasks:read", "tasks:write"],
    )
    bob_today = await client.get(
        "/v1/tasks/today",
        headers={"Authorization": f"Bearer {bob_tok}"},
    )
    assert bob_today.status_code == 200
    assert bob_today.json()["items"] == []
    assert bob_today.json()["counts"]["total_open"] == 0
