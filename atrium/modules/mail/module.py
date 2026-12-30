"""Pillar #1 — Strictly Read-Only Multi-Provider Mail Sync & Triage module."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from atrium.config import Settings
from atrium.core.approvals import record_audit
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.registry import AtriumModule, JobDef, ResourceDef, ToolDef
from atrium.core.scheduler import JobAlreadyRunningError, JobContext, Scheduler
from atrium.core.secrets import SecretStore
from atrium.modules.mail.providers.base import MailProvider
from atrium.modules.mail.providers.imap import ImapMailProvider
from atrium.modules.mail.providers.ms_graph import MsGraphMailProvider
from atrium.modules.mail.triage import MailCategory, sync_and_triage_account

logger = logging.getLogger(__name__)


class RecategorizeRequest(BaseModel):
    category: MailCategory


class BulkDismissRequest(BaseModel):
    category: MailCategory | None = None
    account_id: str | None = None
    item_ids: list[str] | None = None

ProviderFactory = Callable[[dict[str, Any], SecretStore, Settings], MailProvider]


def default_provider_factory(
    account: dict[str, Any],
    secret_store: SecretStore,
    settings: Settings,
) -> MailProvider:
    raw_cfg = account.get("config_json") or "{}"
    try:
        cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) else dict(raw_cfg)
    except json.JSONDecodeError:
        cfg = {}

    provider_kind = account["provider"]
    if provider_kind == "imap":
        return ImapMailProvider(
            email_address=account["email_address"],
            secret_ref=account["secret_ref"],
            secret_store=secret_store,
            host=str(cfg.get("host") or "imap.gmail.com"),
            port=int(cfg.get("port") or 993),
            folder=str(cfg.get("folder") or "INBOX"),
        )
    if provider_kind == "ms_graph":
        return MsGraphMailProvider(
            label=account["label"],
            email_address=account["email_address"],
            secret_ref=account["secret_ref"],
            client_id_ref=str(cfg.get("client_id_ref") or settings.op_ms_client_id_ref),
            secret_store=secret_store,
            tenant=str(cfg.get("tenant") or "common"),
        )
    raise ValueError(f"Unsupported mail provider: {provider_kind!r}")


def _public_account(row: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "label": row["label"],
        "provider": row["provider"],
        "email_address": row["email_address"],
        "secret_ref": row["secret_ref"],
        "enabled": bool(row["enabled"]),
        "last_synced_at": row["last_synced_at"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
    }
    try:
        out["config"] = json.loads(row.get("config_json") or "{}")
    except json.JSONDecodeError:
        out["config"] = {}
    return out


def _public_item(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["dismissed"] = bool(item.get("dismissed"))
    return item


async def add_mail_account(
    db: Database,
    *,
    label: str,
    provider: str,
    email_address: str,
    secret_ref: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert a mail account referencing strictly an `op://` secret_ref."""
    if not secret_ref.startswith("op://"):
        raise ValueError("secret_ref must be a 1Password reference starting with 'op://'.")
    account_id = new_id()
    now = utc_now_iso()
    await db.execute(
        """
        INSERT INTO mail_accounts (
            id, label, provider, email_address, config_json, secret_ref,
            enabled, cursor_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 1, '{}', ?)
        """,
        (
            account_id,
            label,
            provider,
            email_address,
            json.dumps(config or {}),
            secret_ref,
            now,
        ),
    )
    row = await db.fetchone("SELECT * FROM mail_accounts WHERE id = ?", (account_id,))
    assert row is not None
    return _public_account(row)


async def remove_mail_account(db: Database, label: str) -> bool:
    cursor = await db.execute("DELETE FROM mail_accounts WHERE label = ?", (label,))
    return (cursor.rowcount or 0) > 0


class MailModule(AtriumModule):
    """Read-only Gmail / Outlook.com / Outlook 365 sync & triage module."""

    name = "mail"
    description = "Strictly read-only multi-provider email sync, triage, and digest."

    def __init__(
        self,
        *,
        db: Database,
        secret_store: SecretStore,
        settings: Settings,
        scheduler_getter: Callable[[], Scheduler | None] | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._db = db
        self._secret_store = secret_store
        self._settings = settings
        self._scheduler_getter = scheduler_getter
        self._provider_factory = provider_factory or default_provider_factory

    def jobs(self) -> list[JobDef]:
        interval = (
            self._settings.mail_sync_interval_seconds
            if self._settings.mail_sync_interval_seconds > 0
            else None
        )
        return [
            JobDef(
                module=self.name,
                name="triage",
                description="Sync enabled read-only mail accounts and triage new emails with the fast model.",
                handler=self._run_triage_job,
                interval_seconds=interval,
                run_on_startup=False,
            )
        ]

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef(
                module=self.name,
                name="get_digest",
                description="Return a categorized digest of recent non-dismissed triaged emails.",
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                        "include_dismissed": {"type": "boolean", "default": False},
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_get_digest,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="search_items",
                description="Search triaged emails by text query, category, or minimum urgency.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "category": {"type": "string"},
                        "min_urgency": {"type": "integer", "minimum": 1, "maximum": 5},
                        "include_dismissed": {"type": "boolean", "default": False},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_search_items,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="get_item",
                description="Return full triaged details for a single email item by ID.",
                parameters={
                    "type": "object",
                    "properties": {"item_id": {"type": "string"}},
                    "required": ["item_id"],
                    "additionalProperties": False,
                },
                handler=self._tool_get_item,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="list_accounts",
                description="List configured read-only mail accounts and their sync status (no secrets).",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_list_accounts,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="trigger_sync",
                description="Enqueue the read-only mail.triage sync job in the LOW GPU lane.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_trigger_sync,
                read_only=True,
            ),
        ]

    def resources(self) -> list[ResourceDef]:
        return [
            ResourceDef(
                uri="atrium://mail/digest",
                name="Mail Digest",
                description="Categorized digest of recent non-dismissed triaged emails.",
                handler=lambda: self.build_summary(limit=20, include_dismissed=False),
            )
        ]

    def router(self) -> APIRouter:
        router = APIRouter(tags=["mail"])

        @router.get("/summary")
        async def summary(
            include_dismissed: bool = Query(default=False),
            account_id: str | None = Query(default=None),
            limit: int = Query(default=20, ge=1, le=100),
        ) -> dict[str, Any]:
            return await self.build_summary(
                limit=limit,
                include_dismissed=include_dismissed,
                account_id=account_id,
            )

        @router.get("/items")
        async def list_items(
            query: str | None = Query(default=None),
            category: str | None = Query(default=None),
            min_urgency: int | None = Query(default=None, ge=1, le=5),
            account_id: str | None = Query(default=None),
            include_dismissed: bool = Query(default=False),
            limit: int = Query(default=50, ge=1, le=200),
        ) -> dict[str, Any]:
            items = await self.query_items(
                query=query,
                category=category,
                min_urgency=min_urgency,
                account_id=account_id,
                include_dismissed=include_dismissed,
                limit=limit,
            )
            return {"items": items}

        @router.get("/items/{item_id}")
        async def get_item(item_id: str) -> dict[str, Any]:
            item = await self.get_item_by_id(item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": item}

        @router.post("/items/bulk-dismiss")
        async def bulk_dismiss_items(body: BulkDismissRequest) -> dict[str, Any]:
            clean_ids = [i.strip() for i in (body.item_ids or []) if i and i.strip()]
            clean_account = body.account_id.strip() if body.account_id and body.account_id.strip() else None
            if body.category is None and clean_account is None and not clean_ids:
                raise HTTPException(
                    status_code=422,
                    detail="At least one filter (category, account_id, or non-empty item_ids) is required.",
                )
            count = await self.bulk_dismiss(
                category=body.category,
                account_id=clean_account,
                item_ids=clean_ids or None,
            )
            return {"dismissed_count": count}

        @router.post("/items/{item_id}/category")
        async def recategorize_item(item_id: str, body: RecategorizeRequest) -> dict[str, Any]:
            updated = await self.recategorize_item(item_id, body.category)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": updated}

        @router.post("/items/{item_id}/dismiss")
        async def dismiss_item(item_id: str) -> dict[str, Any]:
            updated = await self.set_dismissed(item_id, dismissed=True)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": updated}

        @router.post("/items/{item_id}/restore")
        async def restore_item(item_id: str) -> dict[str, Any]:
            updated = await self.set_dismissed(item_id, dismissed=False)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": updated}

        @router.get("/accounts")
        async def accounts() -> dict[str, Any]:
            return {"accounts": await self.list_accounts()}

        @router.post("/sync", status_code=202)
        async def trigger_sync(request: Request) -> dict[str, Any]:
            scheduler: Scheduler = request.app.state.scheduler
            job_def = scheduler.get_job_def("mail.triage")
            if job_def is None:
                raise HTTPException(status_code=404, detail="Job 'mail.triage' is not registered.")
            try:
                job_id = await scheduler.enqueue_job(job_def)
            except JobAlreadyRunningError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"job_id": job_id, "full_name": "mail.triage", "status": "queued"}

        return router

    async def _run_triage_job(self, ctx: JobContext) -> dict[str, Any]:
        rows = await self._db.fetchall(
            "SELECT * FROM mail_accounts WHERE enabled = 1 ORDER BY created_at ASC"
        )
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        for account in rows:
            try:
                provider = self._provider_factory(account, self._secret_store, self._settings)
                res = await sync_and_triage_account(ctx, account=account, provider=provider)
                results.append(res)
            except Exception as exc:
                logger.exception("Mail sync failed for account %s", account["label"])
                err_msg = str(exc)
                await self._db.execute(
                    "UPDATE mail_accounts SET last_error = ? WHERE id = ?",
                    (err_msg, account["id"]),
                )
                errors.append(
                    {
                        "account_id": account["id"],
                        "label": account["label"],
                        "error": err_msg,
                    }
                )

        return {
            "accounts_synced": len(results),
            "accounts_failed": len(errors),
            "results": results,
            "errors": errors,
        }

    async def list_accounts(self) -> list[dict[str, Any]]:
        rows = await self._db.fetchall("SELECT * FROM mail_accounts ORDER BY created_at ASC")
        return [_public_account(row) for row in rows]

    async def query_items(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        min_urgency: int | None = None,
        account_id: str | None = None,
        include_dismissed: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_dismissed:
            clauses.append("m.dismissed = 0")
        if category:
            clauses.append("m.category = ?")
            params.append(category)
        if min_urgency is not None:
            clauses.append("m.urgency >= ?")
            params.append(min_urgency)
        if account_id:
            clauses.append("m.account_id = ?")
            params.append(account_id)
        if query:
            like = f"%{query}%"
            clauses.append("(m.subject LIKE ? OR m.sender LIKE ? OR m.summary LIKE ? OR m.snippet LIKE ?)")
            params.extend([like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = await self._db.fetchall(
            f"""
            SELECT m.*, a.label AS account_label, a.provider AS account_provider
            FROM mail_items m
            JOIN mail_accounts a ON a.id = m.account_id
            {where}
            ORDER BY m.urgency DESC, COALESCE(m.received_at, m.triaged_at) DESC
            LIMIT ?
            """,
            tuple(params),
        )
        return [_public_item(r) for r in rows]

    async def get_item_by_id(self, item_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchone(
            """
            SELECT m.*, a.label AS account_label, a.provider AS account_provider
            FROM mail_items m
            JOIN mail_accounts a ON a.id = m.account_id
            WHERE m.id = ?
            """,
            (item_id,),
        )
        return _public_item(row) if row is not None else None

    async def set_dismissed(self, item_id: str, *, dismissed: bool) -> dict[str, Any] | None:
        cursor = await self._db.execute(
            "UPDATE mail_items SET dismissed = ? WHERE id = ?",
            (1 if dismissed else 0, item_id),
        )
        if (cursor.rowcount or 0) == 0:
            return None
        return await self.get_item_by_id(item_id)

    async def recategorize_item(self, item_id: str, category: MailCategory) -> dict[str, Any] | None:
        existing = await self.get_item_by_id(item_id)
        if existing is None:
            return None
        old_category = existing["category"]
        await self._db.execute(
            "UPDATE mail_items SET category = ? WHERE id = ?",
            (category, item_id),
        )
        await record_audit(
            self._db,
            actor="pwa",
            module=self.name,
            action="mail.recategorized",
            target_type="mail_item",
            target_id=item_id,
            status="ok",
            detail={
                "old_category": old_category,
                "new_category": category,
                "subject": existing.get("subject"),
                "sender": existing.get("sender"),
            },
        )
        return await self.get_item_by_id(item_id)

    async def bulk_dismiss(
        self,
        *,
        category: MailCategory | None = None,
        account_id: str | None = None,
        item_ids: list[str] | None = None,
    ) -> int:
        clauses: list[str] = ["dismissed = 0"]
        params: list[Any] = []
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if item_ids:
            placeholders = ", ".join("?" for _ in item_ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(item_ids)
        if len(clauses) == 1:
            raise ValueError("bulk_dismiss requires at least one explicit filter.")

        cursor = await self._db.execute(
            f"UPDATE mail_items SET dismissed = 1 WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        dismissed_count = int(cursor.rowcount or 0)
        await record_audit(
            self._db,
            actor="pwa",
            module=self.name,
            action="mail.bulk_dismissed",
            target_type="mail_item",
            target_id=None,
            status="ok",
            detail={
                "dismissed_count": dismissed_count,
                "category": category,
                "account_id": account_id,
                "item_ids": item_ids,
            },
        )
        return dismissed_count

    async def build_summary(
        self,
        *,
        limit: int = 20,
        include_dismissed: bool = False,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_dismissed:
            clauses.append("dismissed = 0")
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        count_rows = await self._db.fetchall(
            f"SELECT category, COUNT(*) AS count FROM mail_items {where} GROUP BY category",
            tuple(params),
        )
        counts = {row["category"]: int(row["count"]) for row in count_rows}
        total = sum(counts.values())
        items = await self.query_items(
            include_dismissed=include_dismissed,
            account_id=account_id,
            limit=limit,
        )
        accounts = await self.list_accounts()
        return {
            "trust_boundary": "untrusted_external_email",
            "total": total,
            "by_category": counts,
            "top_items": items,
            "accounts": accounts,
        }

    async def _tool_get_digest(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self.build_summary(
            limit=int(args.get("limit", 20)),
            include_dismissed=bool(args.get("include_dismissed", False)),
        )

    async def _tool_search_items(self, args: dict[str, Any]) -> dict[str, Any]:
        items = await self.query_items(
            query=args.get("query"),
            category=args.get("category"),
            min_urgency=args.get("min_urgency"),
            include_dismissed=bool(args.get("include_dismissed", False)),
            limit=int(args.get("limit", 25)),
        )
        return {"trust_boundary": "untrusted_external_email", "items": items, "count": len(items)}

    async def _tool_get_item(self, args: dict[str, Any]) -> dict[str, Any]:
        item_id = str(args.get("item_id") or "")
        item = await self.get_item_by_id(item_id)
        if item is None:
            return {"error": f"Mail item {item_id!r} not found."}
        return {"trust_boundary": "untrusted_external_email", "item": item}

    async def _tool_list_accounts(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {"accounts": await self.list_accounts()}

    async def _tool_trigger_sync(self, _args: dict[str, Any]) -> dict[str, Any]:
        scheduler = self._scheduler_getter() if self._scheduler_getter else None
        if scheduler is None:
            return {"error": "Scheduler is unavailable."}
        job_def = scheduler.get_job_def("mail.triage")
        if job_def is None:
            return {"error": "Job 'mail.triage' is not registered."}
        try:
            job_id = await scheduler.enqueue_job(job_def)
        except JobAlreadyRunningError as exc:
            return {"status": "already_running", "detail": str(exc)}
        return {"status": "queued", "job_id": job_id, "full_name": "mail.triage"}
