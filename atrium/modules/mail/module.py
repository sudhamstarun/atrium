"""Pillar #1 — Attention-First Multi-Provider Mail Sync, Filing & Safe Drafting module."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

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
from atrium.core.llm import LLMClient
from atrium.core.registry import AtriumModule, JobDef, ResourceDef, ToolDef
from atrium.core.scheduler import JobAlreadyRunningError, JobContext, Scheduler
from atrium.core.secrets import SecretStore
from atrium.modules.mail.drafting import (
    generate_draft,
    get_draft,
    list_drafts,
    push_draft,
    update_draft,
)
from atrium.modules.mail.providers.base import MailProvider, parse_sender_identity
from atrium.modules.mail.providers.imap import ImapMailProvider
from atrium.modules.mail.providers.ms_graph import MsGraphMailProvider
from atrium.modules.mail.rules import (
    RuleMatchType,
    delete_rule,
    list_noisy_senders,
    list_rules,
    upsert_rule,
)
from atrium.modules.mail.triage import MailCategory, sync_and_triage_account

logger = logging.getLogger(__name__)


class RecategorizeRequest(BaseModel):
    category: MailCategory
    apply_to_sender: bool = False


class BulkDismissRequest(BaseModel):
    category: MailCategory | None = None
    account_id: str | None = None
    item_ids: list[str] | None = None


class CreateRuleRequest(BaseModel):
    match_type: RuleMatchType
    pattern: str
    category: MailCategory
    source: str = "manual"


class CreateDraftRequest(BaseModel):
    instructions: str | None = None


class UpdateDraftRequest(BaseModel):
    body_text: str | None = None
    subject: str | None = None
    to_address: str | None = None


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
            graph_scope_mode=str(cfg.get("graph_scope_mode") or "read_only"),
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
    item["is_bulk"] = bool(item.get("is_bulk"))
    return item


def mail_secret_item_title(
    label: str,
    *,
    user_id: str = ADMIN_USER_ID,
    user_slug: str | None = None,
) -> str:
    """Namespace non-admin 1Password items while preserving existing admin items untouched."""
    if user_id == ADMIN_USER_ID or not user_slug or user_slug == "tarun":
        return f"Mail - {label}"
    return f"Mail - {user_slug} - {label}"


def _req_mail_scope(scope: str) -> AuthPrincipal:
    principal = require_principal()
    try:
        return require_scope(scope, principal)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


async def add_mail_account(
    db: Database,
    *,
    label: str,
    provider: str,
    email_address: str,
    secret_ref: str,
    config: dict[str, Any] | None = None,
    user_id: str = ADMIN_USER_ID,
) -> dict[str, Any]:
    """Insert a mail account scoped to `user_id` referencing strictly an `op://` secret_ref."""
    if not secret_ref.startswith("op://"):
        raise ValueError("secret_ref must be a 1Password reference starting with 'op://'.")
    account_id = new_id()
    now = utc_now_iso()
    await db.execute(
        """
        INSERT INTO mail_accounts (
            id, user_id, label, provider, email_address, config_json, secret_ref,
            enabled, cursor_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, '{}', ?)
        """,
        (
            account_id,
            user_id,
            label,
            provider,
            email_address,
            json.dumps(config or {}),
            secret_ref,
            now,
        ),
    )
    row = await db.fetchone(
        "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
        (account_id, user_id),
    )
    assert row is not None
    return _public_account(row)


async def remove_mail_account(db: Database, label: str, *, user_id: str = ADMIN_USER_ID) -> bool:
    cursor = await db.execute(
        "DELETE FROM mail_accounts WHERE label = ? AND user_id = ?",
        (label, user_id),
    )
    return (cursor.rowcount or 0) > 0


class MailModule(AtriumModule):
    """Attention-first Gmail / Outlook.com / Outlook 365 sync, filing & safe drafting module."""

    name = "mail"
    description = "Attention-first email sync, rules, safe archiving, and draft replies (never sends/deletes)."

    def __init__(
        self,
        *,
        db: Database,
        secret_store: SecretStore,
        settings: Settings,
        scheduler_getter: Callable[[], Scheduler | None] | None = None,
        llm_getter: Callable[[], LLMClient | None] | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._db = db
        self._secret_store = secret_store
        self._settings = settings
        self._scheduler_getter = scheduler_getter
        self._llm_getter = llm_getter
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
                description="Enqueue the mail.triage sync & filing job in the LOW GPU lane.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_trigger_sync,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="list_rules",
                description="List deterministic mail rules evaluated before the LLM classifier.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_list_rules,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="list_noisy_senders",
                description="List top noisy/bulk senders with unsubscribe URLs and rule status.",
                parameters={
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "default": "noise"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                    },
                    "additionalProperties": False,
                },
                handler=self._tool_list_noisy_senders,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="draft_reply",
                description="Generate a local plain-text reply draft stored in SQLite (never sent).",
                parameters={
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string"},
                        "instructions": {"type": "string"},
                    },
                    "required": ["item_id"],
                    "additionalProperties": False,
                },
                handler=self._tool_draft_reply,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="add_rule",
                description="Create or update a deterministic mail sorting rule (requires approval).",
                parameters={
                    "type": "object",
                    "properties": {
                        "match_type": {
                            "type": "string",
                            "enum": ["sender_email", "sender_domain", "subject_contains"],
                        },
                        "pattern": {"type": "string"},
                        "category": {
                            "type": "string",
                            "enum": [
                                "needs_attention",
                                "security_otp",
                                "paper_trail",
                                "reading",
                                "noise",
                            ],
                        },
                    },
                    "required": ["match_type", "pattern", "category"],
                    "additionalProperties": False,
                },
                handler=self._tool_add_rule,
                read_only=False,
            ),
            ToolDef(
                module=self.name,
                name="push_draft",
                description="Push a local draft into Gmail or Outlook Drafts folder (requires approval; never sends).",
                parameters={
                    "type": "object",
                    "properties": {"draft_id": {"type": "string"}},
                    "required": ["draft_id"],
                    "additionalProperties": False,
                },
                handler=self._tool_push_draft,
                read_only=False,
            ),
        ]

    def resources(self) -> list[ResourceDef]:
        return [
            ResourceDef(
                uri="atrium://mail/digest",
                name="Mail Digest",
                description="Categorized digest of recent non-dismissed triaged emails.",
                handler=lambda: self.build_summary(
                    limit=20,
                    include_dismissed=False,
                    user_id=require_principal().user_id,
                ),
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
            principal = _req_mail_scope("mail:read")
            return await self.build_summary(
                limit=limit,
                include_dismissed=include_dismissed,
                account_id=account_id,
                user_id=principal.user_id,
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
            principal = _req_mail_scope("mail:read")
            items = await self.query_items(
                query=query,
                category=category,
                min_urgency=min_urgency,
                account_id=account_id,
                include_dismissed=include_dismissed,
                limit=limit,
                user_id=principal.user_id,
            )
            return {"items": items}

        @router.get("/items/{item_id}")
        async def get_item(item_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            item = await self.get_item_by_id(item_id, user_id=principal.user_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": item}

        @router.post("/items/bulk-dismiss")
        async def bulk_dismiss_items(body: BulkDismissRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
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
                user_id=principal.user_id,
                actor=principal.actor,
            )
            return {"dismissed_count": count}

        @router.post("/items/{item_id}/category")
        async def recategorize_item(item_id: str, body: RecategorizeRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            updated, created_rule = await self.recategorize_item(
                item_id,
                body.category,
                apply_to_sender=body.apply_to_sender,
                user_id=principal.user_id,
                actor=principal.actor,
            )
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            payload: dict[str, Any] = {"item": updated}
            if created_rule is not None:
                payload["rule"] = created_rule
            return payload

        @router.get("/rules")
        async def get_rules() -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            return {"rules": await list_rules(self._db, user_id=principal.user_id)}

        @router.post("/rules", status_code=201)
        async def create_rule(body: CreateRuleRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            try:
                rule = await upsert_rule(
                    self._db,
                    user_id=principal.user_id,
                    match_type=body.match_type,
                    pattern=body.pattern,
                    category=body.category,
                    source=body.source,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.rule_created",
                target_type="mail_rule",
                target_id=rule["id"],
                status="ok",
                detail={
                    "match_type": rule["match_type"],
                    "pattern": rule["pattern"],
                    "category": rule["category"],
                    "source": rule["source"],
                },
            )
            return {"rule": rule}

        @router.delete("/rules/{rule_id}")
        async def remove_rule(rule_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            deleted = await delete_rule(self._db, rule_id, user_id=principal.user_id)
            if not deleted:
                raise HTTPException(status_code=404, detail=f"Mail rule {rule_id!r} not found.")
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.rule_deleted",
                target_type="mail_rule",
                target_id=rule_id,
                status="ok",
                detail={},
            )
            return {"deleted": True, "id": rule_id}

        @router.get("/senders")
        async def get_senders(
            category: str | None = Query(default="noise"),
            limit: int = Query(default=30, ge=1, le=100),
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            cat_filter = category.strip() if category and category.strip() else None
            senders = await list_noisy_senders(
                self._db,
                user_id=principal.user_id,
                category=cat_filter,
                limit=limit,
            )
            return {"senders": senders}

        @router.post("/items/{item_id}/draft", status_code=201)
        async def create_item_draft(
            item_id: str,
            body: CreateDraftRequest | None = None,
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            item = await self.get_item_by_id(item_id, user_id=principal.user_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            llm = self._llm_getter() if self._llm_getter else None
            if llm is None:
                raise HTTPException(status_code=503, detail="LLM client is unavailable.")
            draft = await generate_draft(
                self._db,
                llm,
                self._settings,
                item=item,
                instructions=body.instructions if body else None,
            )
            return {"draft": draft}

        @router.get("/drafts")
        async def get_drafts(
            item_id: str | None = Query(default=None),
            status: str | None = Query(default=None),
            limit: int = Query(default=50, ge=1, le=200),
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            drafts = await list_drafts(
                self._db,
                user_id=principal.user_id,
                item_id=item_id,
                status=status,
                limit=limit,
            )
            return {"drafts": drafts}

        @router.patch("/drafts/{draft_id}")
        async def patch_draft(draft_id: str, body: UpdateDraftRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            updated = await update_draft(
                self._db,
                draft_id,
                user_id=principal.user_id,
                body_text=body.body_text,
                subject=body.subject,
                to_address=body.to_address,
            )
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail draft {draft_id!r} not found.")
            return {"draft": updated}

        @router.post("/drafts/{draft_id}/push")
        async def push_mail_draft(draft_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            try:
                draft = await self.push_draft_by_id(
                    draft_id,
                    user_id=principal.user_id,
                    actor=principal.actor,
                )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {"draft": draft}

        @router.post("/items/{item_id}/dismiss")
        async def dismiss_item(item_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            updated = await self.set_dismissed(item_id, dismissed=True, user_id=principal.user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": updated}

        @router.post("/items/{item_id}/restore")
        async def restore_item(item_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            updated = await self.set_dismissed(item_id, dismissed=False, user_id=principal.user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": updated}

        @router.get("/accounts")
        async def accounts() -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            return {"accounts": await self.list_accounts(user_id=principal.user_id)}

        @router.post("/sync", status_code=202)
        async def trigger_sync(request: Request) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            scheduler: Scheduler = request.app.state.scheduler
            job_def = scheduler.get_job_def("mail.triage")
            if job_def is None:
                raise HTTPException(status_code=404, detail="Job 'mail.triage' is not registered.")
            sync_payload = None if principal.is_admin else {"user_id": principal.user_id}
            try:
                job_id = await scheduler.enqueue_job(
                    job_def,
                    payload=sync_payload,
                    user_id=principal.user_id,
                )
            except JobAlreadyRunningError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"job_id": job_id, "full_name": "mail.triage", "status": "queued"}

        return router

    async def _run_triage_job(self, ctx: JobContext) -> dict[str, Any]:
        target_user_id = (ctx.payload or {}).get("user_id")
        if target_user_id:
            rows = await self._db.fetchall(
                "SELECT * FROM mail_accounts WHERE enabled = 1 AND user_id = ? ORDER BY created_at ASC",
                (target_user_id,),
            )
        else:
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
                        "user_id": account.get("user_id"),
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

    async def list_accounts(self, *, user_id: str = ADMIN_USER_ID) -> list[dict[str, Any]]:
        rows = await self._db.fetchall(
            "SELECT * FROM mail_accounts WHERE user_id = ? ORDER BY created_at ASC",
            (user_id,),
        )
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
        user_id: str = ADMIN_USER_ID,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["m.user_id = ?"]
        params: list[Any] = [user_id]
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

        where = f"WHERE {' AND '.join(clauses)}"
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

    async def get_item_by_id(
        self,
        item_id: str,
        *,
        user_id: str = ADMIN_USER_ID,
    ) -> dict[str, Any] | None:
        row = await self._db.fetchone(
            """
            SELECT m.*, a.label AS account_label, a.provider AS account_provider
            FROM mail_items m
            JOIN mail_accounts a ON a.id = m.account_id
            WHERE m.id = ? AND m.user_id = ?
            """,
            (item_id, user_id),
        )
        return _public_item(row) if row is not None else None

    async def set_dismissed(
        self,
        item_id: str,
        *,
        dismissed: bool,
        user_id: str = ADMIN_USER_ID,
    ) -> dict[str, Any] | None:
        cursor = await self._db.execute(
            "UPDATE mail_items SET dismissed = ? WHERE id = ? AND user_id = ?",
            (1 if dismissed else 0, item_id, user_id),
        )
        if (cursor.rowcount or 0) == 0:
            return None
        return await self.get_item_by_id(item_id, user_id=user_id)

    async def recategorize_item(
        self,
        item_id: str,
        category: MailCategory,
        *,
        apply_to_sender: bool = False,
        user_id: str = ADMIN_USER_ID,
        actor: str = "pwa",
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        existing = await self.get_item_by_id(item_id, user_id=user_id)
        if existing is None:
            return None, None
        old_category = existing["category"]
        await self._db.execute(
            "UPDATE mail_items SET category = ? WHERE id = ? AND user_id = ?",
            (category, item_id, user_id),
        )
        created_rule: dict[str, Any] | None = None
        if apply_to_sender:
            sender_email = (existing.get("sender_email") or "").strip().lower()
            if not sender_email:
                parsed_email, _ = parse_sender_identity(existing.get("sender"))
                sender_email = parsed_email or ""
            if sender_email:
                created_rule = await upsert_rule(
                    self._db,
                    user_id=user_id,
                    match_type="sender_email",
                    pattern=sender_email,
                    category=category,
                    source="pwa",
                )
        await record_audit(
            self._db,
            user_id=user_id,
            actor=actor,
            module=self.name,
            action="mail.recategorized",
            target_type="mail_item",
            target_id=item_id,
            status="ok",
            detail={
                "old_category": old_category,
                "new_category": category,
                "apply_to_sender": apply_to_sender,
                "rule_id": created_rule["id"] if created_rule else None,
                "subject": existing.get("subject"),
                "sender": existing.get("sender"),
            },
        )
        return await self.get_item_by_id(item_id, user_id=user_id), created_rule

    async def push_draft_by_id(
        self,
        draft_id: str,
        *,
        user_id: str = ADMIN_USER_ID,
        actor: str = "pwa",
    ) -> dict[str, Any]:
        draft = await get_draft(self._db, draft_id, user_id=user_id)
        if draft is None:
            raise LookupError(f"Mail draft {draft_id!r} not found.")
        item = await self._db.fetchone(
            "SELECT * FROM mail_items WHERE id = ? AND user_id = ?",
            (draft["item_id"], user_id),
        )
        if item is None:
            raise LookupError(f"Mail item {draft['item_id']!r} not found.")
        account = await self._db.fetchone(
            "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
            (draft["account_id"], user_id),
        )
        if account is None:
            raise LookupError(f"Mail account {draft['account_id']!r} not found.")
        provider = self._provider_factory(account, self._secret_store, self._settings)
        return await push_draft(
            self._db,
            draft=draft,
            item=item,
            account=account,
            provider=provider,
            actor=actor,
        )

    async def bulk_dismiss(
        self,
        *,
        category: MailCategory | None = None,
        account_id: str | None = None,
        item_ids: list[str] | None = None,
        user_id: str = ADMIN_USER_ID,
        actor: str = "pwa",
    ) -> int:
        clauses: list[str] = ["user_id = ?", "dismissed = 0"]
        params: list[Any] = [user_id]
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
        if len(clauses) == 2:
            raise ValueError("bulk_dismiss requires at least one explicit filter.")

        cursor = await self._db.execute(
            f"UPDATE mail_items SET dismissed = 1 WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        dismissed_count = int(cursor.rowcount or 0)
        await record_audit(
            self._db,
            user_id=user_id,
            actor=actor,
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
        user_id: str = ADMIN_USER_ID,
    ) -> dict[str, Any]:
        clauses: list[str] = ["user_id = ?"]
        params: list[Any] = [user_id]
        if not include_dismissed:
            clauses.append("dismissed = 0")
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        where = f"WHERE {' AND '.join(clauses)}"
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
            user_id=user_id,
        )
        accounts = await self.list_accounts(user_id=user_id)
        return {
            "trust_boundary": "untrusted_external_email",
            "filing_mode": self._settings.mail_filing_mode,
            "otp_expiry_minutes": self._settings.mail_otp_expiry_minutes,
            "total": total,
            "by_category": counts,
            "top_items": items,
            "accounts": accounts,
        }

    async def _tool_get_digest(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return await self.build_summary(
            limit=int(args.get("limit", 20)),
            include_dismissed=bool(args.get("include_dismissed", False)),
            user_id=principal.user_id,
        )

    async def _tool_search_items(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        items = await self.query_items(
            query=args.get("query"),
            category=args.get("category"),
            min_urgency=args.get("min_urgency"),
            include_dismissed=bool(args.get("include_dismissed", False)),
            limit=int(args.get("limit", 25)),
            user_id=principal.user_id,
        )
        return {"trust_boundary": "untrusted_external_email", "items": items, "count": len(items)}

    async def _tool_get_item(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        item_id = str(args.get("item_id") or "")
        item = await self.get_item_by_id(item_id, user_id=principal.user_id)
        if item is None:
            return {"error": f"Mail item {item_id!r} not found."}
        return {"trust_boundary": "untrusted_external_email", "item": item}

    async def _tool_list_accounts(self, _args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return {"accounts": await self.list_accounts(user_id=principal.user_id)}

    async def _tool_trigger_sync(self, _args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        scheduler = self._scheduler_getter() if self._scheduler_getter else None
        if scheduler is None:
            return {"error": "Scheduler is unavailable."}
        job_def = scheduler.get_job_def("mail.triage")
        if job_def is None:
            return {"error": "Job 'mail.triage' is not registered."}
        sync_payload = None if principal.is_admin else {"user_id": principal.user_id}
        try:
            job_id = await scheduler.enqueue_job(
                job_def,
                payload=sync_payload,
                user_id=principal.user_id,
            )
        except JobAlreadyRunningError as exc:
            return {"status": "already_running", "detail": str(exc)}
        return {"status": "queued", "job_id": job_id, "full_name": "mail.triage"}

    async def _tool_list_rules(self, _args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return {"rules": await list_rules(self._db, user_id=principal.user_id)}

    async def _tool_list_noisy_senders(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        category = args.get("category")
        cat_filter = str(category).strip() if category and str(category).strip() else None
        limit = int(args.get("limit", 30))
        return {
            "trust_boundary": "untrusted_external_email",
            "senders": await list_noisy_senders(
                self._db,
                user_id=principal.user_id,
                category=cat_filter,
                limit=limit,
            ),
        }

    async def _tool_draft_reply(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        item_id = str(args.get("item_id") or "")
        item = await self.get_item_by_id(item_id, user_id=principal.user_id)
        if item is None:
            return {"error": f"Mail item {item_id!r} not found."}
        llm = self._llm_getter() if self._llm_getter else None
        if llm is None:
            return {"error": "LLM client is unavailable."}
        draft = await generate_draft(
            self._db,
            llm,
            self._settings,
            item=item,
            instructions=args.get("instructions"),
        )
        return {"draft": draft, "status": "local_only"}

    async def _tool_add_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        rule = await upsert_rule(
            self._db,
            user_id=principal.user_id,
            match_type=args["match_type"],
            pattern=str(args["pattern"]),
            category=args["category"],
            source="mcp",
        )
        return {"rule": rule}

    async def _tool_push_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return {
            "draft": await self.push_draft_by_id(
                str(args["draft_id"]),
                user_id=principal.user_id,
                actor=principal.actor,
            )
        }
