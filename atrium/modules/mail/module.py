"""Pillar #1 — Attention-First Multi-Provider Mail Sync, Filing & Safe Drafting module."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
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
from atrium.core.llm import LLMClient
from atrium.core.registry import AtriumModule, JobDef, ResourceDef, ToolDef
from atrium.core.scheduler import JobAlreadyRunningError, JobContext, Scheduler
from atrium.core.secrets import SecretStore
from atrium.modules.mail.attachments import extract_attachment_content
from atrium.modules.mail.backfill import run_backfill_sweep
from atrium.modules.mail.drafting import (
    create_manual_draft,
    delete_draft,
    generate_draft,
    get_draft,
    get_user_mail_style,
    list_drafts,
    process_draft_trigger_folder,
    push_draft,
    set_user_mail_style,
    update_draft,
)
from atrium.modules.mail.filing import (
    apply_filing_for_item,
    archive_item_externally,
    backfill_pending_filing,
    effective_filing_mode,
    prune_retention_data,
)
from atrium.modules.mail.providers.base import (
    MailProvider,
    build_gmail_web_link,
    parse_sender_identity,
)
from atrium.modules.mail.providers.imap import ImapMailProvider
from atrium.modules.mail.providers.ms_graph import (
    MsGraphMailProvider,
    complete_device_code_flow,
    initiate_device_code_flow,
)
from atrium.modules.mail.rules import (
    RuleMatchType,
    apply_rule_retroactively,
    delete_rule,
    list_noisy_senders,
    list_rules,
    update_rule,
    upsert_rule,
)
from atrium.modules.mail.triage import MailCategory, retriage_stored_item, sync_and_triage_account

logger = logging.getLogger(__name__)

FilingModeValue = Literal["shadow", "label_only", "auto_file"]
MailSortMode = Literal["urgency", "newest"]


class RecategorizeRequest(BaseModel):
    category: MailCategory
    apply_to_sender: bool = False
    apply_retroactively: bool = True
    refile: bool = True


class DismissItemRequest(BaseModel):
    archive_external: bool = False


class BulkDismissRequest(BaseModel):
    category: MailCategory | None = None
    account_id: str | None = None
    item_ids: list[str] | None = None


class CreateRuleRequest(BaseModel):
    match_type: RuleMatchType
    pattern: str
    category: MailCategory
    source: str = "manual"
    apply_retroactively: bool = True


class UpdateRuleRequest(BaseModel):
    match_type: RuleMatchType | None = None
    pattern: str | None = None
    category: MailCategory | None = None
    enabled: bool | None = None
    apply_retroactively: bool = False


class CreateDraftRequest(BaseModel):
    instructions: str | None = None
    manual: bool = False
    body_text: str | None = None
    subject: str | None = None
    to_address: str | None = None


class UpdateDraftRequest(BaseModel):
    body_text: str | None = None
    subject: str | None = None
    to_address: str | None = None


class BackfillFilingRequest(BaseModel):
    account_id: str | None = None
    include_errors: bool = True
    limit: int = Field(default=50, ge=1, le=200)


class AddGmailAccountRequest(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    email_address: str = Field(min_length=3, max_length=254)
    app_password: str = Field(min_length=1)
    host: str = "imap.gmail.com"
    port: int = Field(default=993, ge=1, le=65535)
    folder: str = "INBOX"
    drafts_folder: str | None = None
    filing_mode: FilingModeValue | None = None


class UpdateMailAccountRequest(BaseModel):
    enabled: bool | None = None
    filing_mode: FilingModeValue | Literal["inherit"] | None = None
    folder: str | None = None
    drafts_folder: str | None = None


class StartOutlookDeviceFlowRequest(BaseModel):
    label: str | None = None
    email_address: str | None = None
    tenant: str = "consumers"
    upgrade_account_id: str | None = None


class UpdateMailStyleRequest(BaseModel):
    style_md: str = ""


class FindMessagesRequest(BaseModel):
    folder: str | None = None
    query: str | None = None
    from_addr: str | None = None
    to_addr: str | None = None
    subject: str | None = None
    since: str | None = None
    before: str | None = None
    unread: bool | None = None
    flagged: bool | None = None
    limit: int = Field(default=25, ge=1, le=100)


class ApplyLabelsRequest(BaseModel):
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    flag: bool | None = None
    mark_read: bool | None = None


class FileMessageRequest(BaseModel):
    destination_folder: str = Field(min_length=1, max_length=256)
    mark_read: bool | None = None


class ComposeDraftRequest(BaseModel):
    body_text: str = Field(min_length=1)
    to: str | None = None
    cc: str | None = None
    subject: str | None = None
    reply_to_ref: str | None = None
    existing_draft_ref: str | None = None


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
            drafts_folder=str(cfg["drafts_folder"]) if cfg.get("drafts_folder") else None,
            label_prefix=settings.mail_label_prefix,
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
            label_prefix=settings.mail_label_prefix,
        )
    raise ValueError(f"Unsupported mail provider: {provider_kind!r}")


def _public_account(row: dict[str, Any], *, default_filing_mode: str = "shadow") -> dict[str, Any]:
    try:
        cfg = json.loads(row.get("config_json") or "{}")
    except json.JSONDecodeError:
        cfg = {}
    override_mode = row.get("filing_mode")
    out: dict[str, Any] = {
        "id": row["id"],
        "label": row["label"],
        "provider": row["provider"],
        "email_address": row["email_address"],
        "secret_ref": row["secret_ref"],
        "enabled": bool(row["enabled"]),
        "filing_mode": override_mode,
        "effective_filing_mode": override_mode or default_filing_mode,
        "graph_scope_mode": str(cfg.get("graph_scope_mode") or "read_only")
        if row["provider"] == "ms_graph"
        else None,
        "last_synced_at": row["last_synced_at"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "config": cfg,
    }
    return out


def _public_item(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["dismissed"] = bool(item.get("dismissed"))
    item["is_bulk"] = bool(item.get("is_bulk"))
    item["has_attachments"] = bool(item.get("has_attachments"))
    item["draft_count"] = int(item.get("draft_count") or 0)
    raw_att = item.pop("attachments_json", None)
    if raw_att:
        try:
            parsed = json.loads(raw_att) if isinstance(raw_att, str) else raw_att
            item["attachments"] = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            item["attachments"] = []
    else:
        item["attachments"] = []

    # Backfill Gmail web deep links on the fly for legacy rows without stored web_link.
    if not item.get("web_link") and item.get("account_provider") == "imap":
        acct_cfg_raw = item.get("account_config_json") or "{}"
        try:
            acct_cfg = json.loads(acct_cfg_raw) if isinstance(acct_cfg_raw, str) else {}
        except json.JSONDecodeError:
            acct_cfg = {}
        host = str(acct_cfg.get("host") or "imap.gmail.com").lower()
        if "gmail" in host:
            item["web_link"] = build_gmail_web_link(item.get("internet_msg_id"), item.get("subject"))
    item.pop("account_config_json", None)
    return item


def mail_secret_item_title(
    label: str,
    *,
    user_id: str = ADMIN_USER_ID,
    user_slug: str | None = None,
) -> str:
    """Namespace non-admin 1Password items while preserving existing admin items untouched."""
    if user_id == ADMIN_USER_ID or not user_slug or user_slug == "admin":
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
    filing_mode: FilingModeValue | None = None,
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
            enabled, filing_mode, cursor_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, '{}', ?)
        """,
        (
            account_id,
            user_id,
            label,
            provider,
            email_address,
            json.dumps(config or {}),
            secret_ref,
            filing_mode,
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
        fast_llm_getter: Callable[[], LLMClient | None] | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._db = db
        self._secret_store = secret_store
        self._settings = settings
        self._scheduler_getter = scheduler_getter
        self._llm_getter = llm_getter
        self._fast_llm_getter = fast_llm_getter
        self._provider_factory = provider_factory or default_provider_factory
        self._device_flows: dict[str, dict[str, Any]] = {}
        self._device_flow_tasks: set[asyncio.Task[None]] = set()

    def jobs(self) -> list[JobDef]:
        interval = (
            self._settings.mail_sync_interval_seconds
            if self._settings.mail_sync_interval_seconds > 0
            else None
        )
        watcher_interval = (
            self._settings.mail_draft_watcher_interval_seconds
            if self._settings.mail_draft_watcher_interval_seconds > 0
            else None
        )
        return [
            JobDef(
                module=self.name,
                name="autopilot",
                description=(
                    "Invisible Inbox Butler: Sent contact memory, 3-tier triage, safe filing, "
                    "conservative auto-drafting, 15m OTP sweep, move learning & retention pruning."
                ),
                handler=self._run_autopilot_job,
                interval_seconds=interval,
                run_on_startup=False,
            ),
            JobDef(
                module=self.name,
                name="draft_watcher",
                description="Fast 2-minute watcher polling Atrium/Draft to draft replies and return emails to INBOX.",
                handler=self._run_draft_watcher_job,
                interval_seconds=watcher_interval,
                run_on_startup=False,
            ),
            JobDef(
                module=self.name,
                name="backfill_sweep",
                description=(
                    "Resumable historical INBOX sweep (bounded lookback, bulk-sender cache, "
                    "live progress, safe cancellation; never touches delta cursors or auto-drafts)."
                ),
                handler=self._run_backfill_sweep_job,
                interval_seconds=None,
                run_on_startup=False,
            ),
        ]

    def tools(self) -> list[ToolDef]:
        return [
            # --- Live Read Primitives (5) ---
            ToolDef(
                module=self.name,
                name="list_accounts",
                description="List configured mail accounts, provider, scope mode, filing mode, and sync status.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_list_accounts,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="list_folders",
                description="List live folders/labels for a mail account with total/unread counts and normalized roles.",
                parameters={
                    "type": "object",
                    "properties": {"account": {"type": "string", "description": "Account label (e.g. gmail, outlook)."}},
                    "required": ["account"],
                    "additionalProperties": False,
                },
                handler=self._tool_list_folders,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="find_messages",
                description="Live search across one folder or all non-Trash/Junk folders, newest first.",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                        "folder": {"type": "string"},
                        "query": {"type": "string"},
                        "from_addr": {"type": "string"},
                        "to_addr": {"type": "string"},
                        "subject": {"type": "string"},
                        "since": {"type": "string"},
                        "before": {"type": "string"},
                        "unread": {"type": "boolean"},
                        "flagged": {"type": "boolean"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
                    },
                    "required": ["account"],
                    "additionalProperties": False,
                },
                handler=self._tool_find_messages,
                read_only=True,
                redact_audit_keys=("query", "subject", "from_addr", "to_addr"),
            ),
            ToolDef(
                module=self.name,
                name="fetch_message",
                description="Fetch full headers, cleaned plain-text body, and attachment metadata by message_ref (never marks read).",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                        "message_ref": {"type": "string"},
                        "max_body_chars": {"type": "integer", "minimum": 200, "maximum": 50000, "default": 8000},
                    },
                    "required": ["account", "message_ref"],
                    "additionalProperties": False,
                },
                handler=self._tool_fetch_message,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="fetch_attachment",
                description="Safely extract attachment text (PDF/Office/ICS/EML/CSV/HTML) or resized image by message_ref and index.",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                        "message_ref": {"type": "string"},
                        "index": {"type": "integer", "minimum": 0},
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "max_chars": {"type": "integer", "minimum": 200, "maximum": 50000, "default": 8000},
                    },
                    "required": ["account", "message_ref", "index"],
                    "additionalProperties": False,
                },
                handler=self._tool_fetch_attachment,
                read_only=True,
            ),
            # --- Safe Write Primitives (Direct + Audited, Strictly Reversible) (3) ---
            ToolDef(
                module=self.name,
                name="apply_labels",
                description="Apply/remove labels or Outlook Master Categories, toggle flag/star, or toggle read state (reversible, audited).",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                        "message_ref": {"type": "string"},
                        "add_labels": {"type": "array", "items": {"type": "string"}},
                        "remove_labels": {"type": "array", "items": {"type": "string"}},
                        "flag": {"type": "boolean"},
                        "mark_read": {"type": "boolean"},
                    },
                    "required": ["account", "message_ref"],
                    "additionalProperties": False,
                },
                handler=self._tool_apply_labels,
                read_only=False,
                safe_write=True,
            ),
            ToolDef(
                module=self.name,
                name="file_message",
                description="Safely move a message to destination_folder (creates nested Atrium/* folders on demand; never deletes).",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                        "message_ref": {"type": "string"},
                        "destination_folder": {"type": "string"},
                        "mark_read": {"type": "boolean"},
                    },
                    "required": ["account", "message_ref", "destination_folder"],
                    "additionalProperties": False,
                },
                handler=self._tool_file_message,
                read_only=False,
                safe_write=True,
            ),
            ToolDef(
                module=self.name,
                name="compose_draft",
                description="Create or update a plain-text draft (brand-new OR Mail-style quoted threaded reply). NEVER sends email.",
                parameters={
                    "type": "object",
                    "properties": {
                        "account": {"type": "string"},
                        "body_text": {"type": "string"},
                        "to": {"type": "string"},
                        "cc": {"type": "string"},
                        "subject": {"type": "string"},
                        "reply_to_ref": {"type": "string"},
                        "existing_draft_ref": {"type": "string"},
                    },
                    "required": ["account", "body_text"],
                    "additionalProperties": False,
                },
                handler=self._tool_compose_draft,
                read_only=False,
                safe_write=True,
                redact_audit_keys=("body_text", "subject", "to", "cc"),
            ),
            # --- Autopilot Controls (3) ---
            ToolDef(
                module=self.name,
                name="list_rules",
                description="List deterministic sorting rules (manual and mailbox_move-learned) with hit counts.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                handler=self._tool_list_rules,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="set_rule",
                description="Upsert or toggle a deterministic sorting rule (reversible, audited).",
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
                                "finance",
                                "deliveries",
                                "jobs",
                                "reading",
                                "noise",
                                "paper_trail",
                            ],
                        },
                        "enabled": {"type": "boolean", "default": True},
                        "apply_retroactively": {"type": "boolean", "default": True},
                    },
                    "required": ["match_type", "pattern", "category"],
                    "additionalProperties": False,
                },
                handler=self._tool_set_rule,
                read_only=False,
                safe_write=True,
            ),
            ToolDef(
                module=self.name,
                name="run_autopilot",
                description="Enqueue Job #1 (mail.autopilot) in the LOW GPU lane for the current user.",
                parameters={
                    "type": "object",
                    "properties": {"account": {"type": "string"}},
                    "additionalProperties": False,
                },
                handler=self._tool_run_autopilot,
                read_only=True,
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
            sort: MailSortMode = Query(default="urgency"),
            offset: int = Query(default=0, ge=0),
            limit: int = Query(default=50, ge=1, le=200),
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            items, total_count = await self.query_items_with_total(
                query=query,
                category=category,
                min_urgency=min_urgency,
                account_id=account_id,
                include_dismissed=include_dismissed,
                sort=sort,
                offset=offset,
                limit=limit,
                user_id=principal.user_id,
            )
            return {
                "items": items,
                "total": total_count,
                "offset": offset,
                "has_more": (offset + len(items)) < total_count,
            }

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
            updated, created_rule, retro_count, filing_outcome = await self.recategorize_item(
                item_id,
                body.category,
                apply_to_sender=body.apply_to_sender,
                apply_retroactively=body.apply_retroactively,
                refile=body.refile,
                user_id=principal.user_id,
                actor=principal.actor,
            )
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            payload: dict[str, Any] = {
                "item": updated,
                "retroactive_count": retro_count,
            }
            if created_rule is not None:
                payload["rule"] = created_rule
            if filing_outcome is not None:
                payload["filing"] = filing_outcome
            return payload

        @router.post("/items/{item_id}/retriage")
        async def retriage_item(item_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            item = await self.get_item_by_id(item_id, user_id=principal.user_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            llm = (
                self._fast_llm_getter()
                if self._fast_llm_getter is not None
                else (self._llm_getter() if self._llm_getter else None)
            )
            if llm is None:
                raise HTTPException(status_code=503, detail="LLM client is unavailable.")
            await retriage_stored_item(self._db, llm, self._settings, item=item)
            refreshed = await self.get_item_by_id(item_id, user_id=principal.user_id)
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.retriaged",
                target_type="mail_item",
                target_id=item_id,
                status="ok",
                detail={"category": refreshed["category"] if refreshed else None},
            )
            return {"item": refreshed}

        @router.post("/filing/backfill")
        async def backfill_filing(body: BackfillFilingRequest | None = None) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            req = body or BackfillFilingRequest()
            return await self.run_filing_backfill(
                user_id=principal.user_id,
                account_id=req.account_id,
                include_errors=req.include_errors,
                limit=req.limit,
                actor=principal.actor,
            )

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
            retro_ids: list[str] = []
            if body.apply_retroactively:
                retro_ids = await apply_rule_retroactively(
                    self._db, rule, user_id=principal.user_id
                )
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
                    "retroactive_count": len(retro_ids),
                },
            )
            return {"rule": rule, "retroactive_count": len(retro_ids)}

        @router.patch("/rules/{rule_id}")
        async def patch_rule(rule_id: str, body: UpdateRuleRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            try:
                updated = await update_rule(
                    self._db,
                    rule_id,
                    user_id=principal.user_id,
                    category=body.category,
                    enabled=body.enabled,
                    match_type=body.match_type,
                    pattern=body.pattern,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail rule {rule_id!r} not found.")
            retro_ids: list[str] = []
            if body.apply_retroactively and updated["enabled"]:
                retro_ids = await apply_rule_retroactively(
                    self._db, updated, user_id=principal.user_id
                )
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.rule_updated",
                target_type="mail_rule",
                target_id=rule_id,
                status="ok",
                detail={
                    "category": updated["category"],
                    "enabled": updated["enabled"],
                    "retroactive_count": len(retro_ids),
                },
            )
            return {"rule": updated, "retroactive_count": len(retro_ids)}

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
            if cat_filter == "all":
                cat_filter = None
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
            if body and body.manual:
                draft = await create_manual_draft(
                    self._db,
                    item=item,
                    body_text=body.body_text or "",
                    subject=body.subject,
                    to_address=body.to_address,
                    user_id=principal.user_id,
                )
                return {"draft": draft}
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

        @router.delete("/drafts/{draft_id}")
        async def remove_draft(draft_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            deleted = await delete_draft(self._db, draft_id, user_id=principal.user_id)
            if not deleted:
                raise HTTPException(status_code=404, detail=f"Mail draft {draft_id!r} not found.")
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.draft_deleted",
                target_type="mail_draft",
                target_id=draft_id,
                status="ok",
                detail={},
            )
            return {"deleted": True, "id": draft_id}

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
        async def dismiss_item(
            item_id: str,
            body: DismissItemRequest | None = None,
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            updated = await self.set_dismissed(item_id, dismissed=True, user_id=principal.user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            payload: dict[str, Any] = {"item": updated}
            if body and body.archive_external:
                try:
                    archive_res = await self.archive_item_by_id(
                        item_id,
                        user_id=principal.user_id,
                        actor=principal.actor,
                    )
                    payload["archive"] = archive_res
                    refreshed = await self.get_item_by_id(item_id, user_id=principal.user_id)
                    if refreshed is not None:
                        payload["item"] = refreshed
                except Exception as exc:
                    payload["archive"] = {"status": "error", "error": str(exc)}
            return payload

        @router.post("/items/{item_id}/restore")
        async def restore_item(item_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            updated = await self.set_dismissed(item_id, dismissed=False, user_id=principal.user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Mail item {item_id!r} not found.")
            return {"item": updated}

        @router.get("/style")
        async def get_style() -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            style_md, source = await get_user_mail_style(
                self._db, self._settings, user_id=principal.user_id
            )
            return {"style_md": style_md, "source": source}

        @router.put("/style")
        async def put_style(body: UpdateMailStyleRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            saved = await set_user_mail_style(
                self._db, user_id=principal.user_id, style_md=body.style_md
            )
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.style_updated",
                target_type="user",
                target_id=principal.user_id,
                status="ok",
                detail={"chars": len(saved)},
            )
            return {"style_md": saved, "source": "user_profile"}

        @router.get("/accounts")
        async def accounts() -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            return {"accounts": await self.list_accounts(user_id=principal.user_id)}

        @router.post("/accounts/gmail", status_code=201)
        async def add_gmail_account_endpoint(body: AddGmailAccountRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            label = body.label.strip()
            existing = await self._db.fetchone(
                "SELECT id FROM mail_accounts WHERE user_id = ? AND label = ?",
                (principal.user_id, label),
            )
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"Mail account {label!r} already exists.")
            item_title = mail_secret_item_title(
                label,
                user_id=principal.user_id,
                user_slug=principal.slug,
            )
            try:
                secret_ref = await self._secret_store.put(
                    item_title,
                    "password",
                    body.app_password.strip(),
                    category="Password",
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Could not store credential: {exc}") from exc

            cfg: dict[str, Any] = {
                "host": body.host.strip() or "imap.gmail.com",
                "port": body.port,
                "folder": body.folder.strip() or "INBOX",
            }
            if body.drafts_folder and body.drafts_folder.strip():
                cfg["drafts_folder"] = body.drafts_folder.strip()

            account = await add_mail_account(
                self._db,
                user_id=principal.user_id,
                label=label,
                provider="imap",
                email_address=body.email_address.strip(),
                secret_ref=secret_ref,
                config=cfg,
                filing_mode=body.filing_mode,
            )
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.account_added",
                target_type="mail_account",
                target_id=account["id"],
                status="ok",
                detail={"label": label, "provider": "imap", "email_address": account["email_address"]},
            )
            return {"account": account}

        @router.patch("/accounts/{account_id}")
        async def update_account_endpoint(
            account_id: str,
            body: UpdateMailAccountRequest,
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            row = await self._db.fetchone(
                "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
                (account_id, principal.user_id),
            )
            if row is None:
                raise HTTPException(status_code=404, detail=f"Mail account {account_id!r} not found.")

            try:
                cfg = json.loads(row.get("config_json") or "{}")
            except json.JSONDecodeError:
                cfg = {}

            updates: list[str] = []
            params: list[Any] = []
            if body.enabled is not None:
                updates.append("enabled = ?")
                params.append(1 if body.enabled else 0)
            if body.filing_mode is not None:
                updates.append("filing_mode = ?")
                params.append(None if body.filing_mode == "inherit" else body.filing_mode)
            cfg_changed = False
            if body.folder is not None and body.folder.strip():
                cfg["folder"] = body.folder.strip()
                cfg_changed = True
            if body.drafts_folder is not None:
                clean_df = body.drafts_folder.strip()
                if clean_df:
                    cfg["drafts_folder"] = clean_df
                else:
                    cfg.pop("drafts_folder", None)
                cfg_changed = True
            if cfg_changed:
                updates.append("config_json = ?")
                params.append(json.dumps(cfg))

            if updates:
                params.extend([account_id, principal.user_id])
                await self._db.execute(
                    f"UPDATE mail_accounts SET {', '.join(updates)} WHERE id = ? AND user_id = ?",
                    tuple(params),
                )
            refreshed = await self._db.fetchone(
                "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
                (account_id, principal.user_id),
            )
            assert refreshed is not None
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.account_updated",
                target_type="mail_account",
                target_id=account_id,
                status="ok",
                detail={"enabled": bool(refreshed["enabled"]), "filing_mode": refreshed["filing_mode"]},
            )
            return {
                "account": _public_account(
                    refreshed, default_filing_mode=self._settings.mail_filing_mode
                )
            }

        @router.delete("/accounts/{account_id}")
        async def remove_account_endpoint(account_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            existing = await self._db.fetchone(
                "SELECT id, label FROM mail_accounts WHERE id = ? AND user_id = ?",
                (account_id, principal.user_id),
            )
            if existing is None:
                raise HTTPException(status_code=404, detail=f"Mail account {account_id!r} not found.")
            await self._db.execute(
                "DELETE FROM mail_accounts WHERE id = ? AND user_id = ?",
                (account_id, principal.user_id),
            )
            await record_audit(
                self._db,
                user_id=principal.user_id,
                actor=principal.actor,
                module=self.name,
                action="mail.account_removed",
                target_type="mail_account",
                target_id=account_id,
                status="ok",
                detail={"label": existing["label"]},
            )
            return {"deleted": True, "id": account_id}

        @router.post("/accounts/outlook/device-flow/start")
        async def start_outlook_device_flow(body: StartOutlookDeviceFlowRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            self._prune_device_flows()

            upgrade_account: dict[str, Any] | None = None
            if body.upgrade_account_id:
                upgrade_account = await self._db.fetchone(
                    "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
                    (body.upgrade_account_id, principal.user_id),
                )
                if upgrade_account is None:
                    raise HTTPException(status_code=404, detail="Outlook account not found.")
                if upgrade_account["provider"] != "ms_graph":
                    raise HTTPException(status_code=422, detail="Account is not an Outlook/Graph account.")
                try:
                    up_cfg = json.loads(upgrade_account.get("config_json") or "{}")
                except json.JSONDecodeError:
                    up_cfg = {}
                label = upgrade_account["label"]
                email_address = upgrade_account["email_address"]
                tenant = str(up_cfg.get("tenant") or "consumers")
                client_id_ref = str(up_cfg.get("client_id_ref") or self._settings.op_ms_client_id_ref)
            else:
                label = (body.label or "").strip()
                email_address = (body.email_address or "").strip()
                tenant = (body.tenant or "consumers").strip() or "consumers"
                client_id_ref = self._settings.op_ms_client_id_ref
                if not label or not email_address:
                    raise HTTPException(
                        status_code=422,
                        detail="label and email_address are required when adding a new Outlook account.",
                    )
                dup = await self._db.fetchone(
                    "SELECT id FROM mail_accounts WHERE user_id = ? AND label = ?",
                    (principal.user_id, label),
                )
                if dup is not None:
                    raise HTTPException(status_code=409, detail=f"Mail account {label!r} already exists.")

            client_id = await self._secret_store.get(client_id_ref)
            if not client_id:
                raise HTTPException(
                    status_code=503,
                    detail=f"Microsoft Entra client_id not configured at {client_id_ref!r}.",
                )

            try:
                app, cache, flow = await initiate_device_code_flow(
                    client_id=client_id,
                    tenant=tenant,
                    upgrade_write=bool(upgrade_account is not None),
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

            flow_id = new_id()
            item_title = mail_secret_item_title(
                label,
                user_id=principal.user_id,
                user_slug=principal.slug,
            )
            flow_record: dict[str, Any] = {
                "id": flow_id,
                "user_id": principal.user_id,
                "status": "pending",
                "user_code": flow.get("user_code"),
                "verification_uri": flow.get("verification_uri") or flow.get("verification_url"),
                "message": flow.get("message"),
                "expires_in": int(flow.get("expires_in") or 900),
                "created_monotonic": time.monotonic(),
                "account": None,
                "error": None,
            }
            self._device_flows[flow_id] = flow_record

            async def _wait_for_flow() -> None:
                try:
                    secret_ref, _result = await complete_device_code_flow(
                        app=app,
                        cache=cache,
                        flow=flow,
                        tenant=tenant,
                        item_title=item_title,
                        secret_store=self._secret_store,
                    )
                    if upgrade_account is not None:
                        try:
                            cfg = json.loads(upgrade_account.get("config_json") or "{}")
                        except json.JSONDecodeError:
                            cfg = {}
                        cfg["graph_scope_mode"] = "read_write"
                        await self._db.execute(
                            "UPDATE mail_accounts SET secret_ref = ?, config_json = ?, last_error = NULL WHERE id = ? AND user_id = ?",
                            (secret_ref, json.dumps(cfg), upgrade_account["id"], principal.user_id),
                        )
                        refreshed = await self._db.fetchone(
                            "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
                            (upgrade_account["id"], principal.user_id),
                        )
                        assert refreshed is not None
                        acct_out = _public_account(
                            refreshed, default_filing_mode=self._settings.mail_filing_mode
                        )
                        audit_action = "mail.account_upgraded"
                    else:
                        acct_out = await add_mail_account(
                            self._db,
                            user_id=principal.user_id,
                            label=label,
                            provider="ms_graph",
                            email_address=email_address,
                            secret_ref=secret_ref,
                            config={"tenant": tenant, "client_id_ref": client_id_ref},
                        )
                        audit_action = "mail.account_added"

                    await record_audit(
                        self._db,
                        user_id=principal.user_id,
                        actor=principal.actor,
                        module=self.name,
                        action=audit_action,
                        target_type="mail_account",
                        target_id=acct_out["id"],
                        status="ok",
                        detail={"label": label, "provider": "ms_graph"},
                    )
                    flow_record["status"] = "completed"
                    flow_record["account"] = acct_out
                except Exception as exc:
                    flow_record["status"] = "failed"
                    flow_record["error"] = str(exc)

            task = asyncio.create_task(_wait_for_flow(), name=f"atrium-ms-flow:{flow_id[:8]}")
            self._device_flow_tasks.add(task)
            task.add_done_callback(self._device_flow_tasks.discard)

            return {
                "flow_id": flow_id,
                "status": "pending",
                "user_code": flow_record["user_code"],
                "verification_uri": flow_record["verification_uri"],
                "message": flow_record["message"],
                "expires_in": flow_record["expires_in"],
            }

        @router.get("/accounts/outlook/device-flow/{flow_id}")
        async def poll_outlook_device_flow(flow_id: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            self._prune_device_flows()
            rec = self._device_flows.get(flow_id)
            if rec is None or rec["user_id"] != principal.user_id:
                raise HTTPException(status_code=404, detail="Device flow not found or expired.")
            return {
                "flow_id": flow_id,
                "status": rec["status"],
                "user_code": rec["user_code"],
                "verification_uri": rec["verification_uri"],
                "account": rec["account"],
                "error": rec["error"],
            }

        @router.post("/sync", status_code=202)
        async def trigger_sync(request: Request) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            scheduler: Scheduler = request.app.state.scheduler
            job_def = scheduler.get_job_def("mail.autopilot")
            if job_def is None:
                raise HTTPException(status_code=404, detail="Job 'mail.autopilot' is not registered.")
            sync_payload = None if principal.is_admin else {"user_id": principal.user_id}
            try:
                job_id = await scheduler.enqueue_job(
                    job_def,
                    payload=sync_payload,
                    user_id=principal.user_id,
                )
            except JobAlreadyRunningError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"job_id": job_id, "full_name": "mail.autopilot", "status": "queued"}

        @router.get("/autopilot/status")
        async def autopilot_status(request: Request) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            scheduler: Scheduler = request.app.state.scheduler
            last_job = await self._db.fetchone(
                """
                SELECT id, name, status, result_json, error, started_at, finished_at, created_at
                FROM jobs
                WHERE module = 'mail' AND name IN ('autopilot', 'triage') AND user_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (principal.user_id,),
            )
            last_run = None
            if last_job is not None:
                raw_res = last_job.get("result_json")
                try:
                    parsed_res = json.loads(raw_res) if raw_res else None
                except json.JSONDecodeError:
                    parsed_res = None
                last_run = {
                    "job_id": last_job["id"],
                    "status": last_job["status"],
                    "result": parsed_res,
                    "error": last_job["error"],
                    "started_at": last_job["started_at"],
                    "finished_at": last_job["finished_at"],
                }
            recent_audit = await self._db.fetchall(
                """
                SELECT id, actor, action, target_type, target_id, status, detail_json, created_at
                FROM audit_log
                WHERE module = 'mail' AND user_id = ?
                  AND action IN (
                      'mail.filed', 'mail.labeled', 'mail.filing_error',
                      'mail.auto_drafted', 'mail.draft_watcher_created',
                      'mail.learned_from_move', 'tool.executed'
                  )
                ORDER BY created_at DESC
                LIMIT 25
                """,
                (principal.user_id,),
            )
            events: list[dict[str, Any]] = []
            for row in recent_audit:
                try:
                    detail = json.loads(row.get("detail_json") or "{}")
                except json.JSONDecodeError:
                    detail = {}
                events.append(
                    {
                        "id": row["id"],
                        "actor": row["actor"],
                        "action": row["action"],
                        "target_id": row["target_id"],
                        "status": row["status"],
                        "detail": detail,
                        "created_at": row["created_at"],
                    }
                )
            last_bf = await self._db.fetchone(
                """
                SELECT id, name, status, result_json, error, started_at, finished_at, created_at
                FROM jobs
                WHERE module = 'mail' AND name = 'backfill_sweep' AND user_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (principal.user_id,),
            )
            backfill_last_run = None
            if last_bf is not None:
                raw_bf = last_bf.get("result_json")
                try:
                    parsed_bf = json.loads(raw_bf) if raw_bf else None
                except json.JSONDecodeError:
                    parsed_bf = None
                backfill_last_run = {
                    "job_id": last_bf["id"],
                    "status": last_bf["status"],
                    "result": parsed_bf,
                    "error": last_bf["error"],
                    "started_at": last_bf["started_at"],
                    "finished_at": last_bf["finished_at"],
                }
            return {
                "running": scheduler.is_job_running("mail.autopilot"),
                "draft_watcher_running": scheduler.is_job_running("mail.draft_watcher"),
                "backfill_running": scheduler.is_job_running("mail.backfill_sweep"),
                "backfill_last_run": backfill_last_run,
                "default_filing_mode": self._settings.mail_filing_mode,
                "otp_expiry_minutes": self._settings.mail_otp_expiry_minutes,
                "last_run": last_run,
                "recent_events": events,
            }

        @router.post("/autopilot/run", status_code=202)
        async def run_autopilot_endpoint(request: Request) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            scheduler: Scheduler = request.app.state.scheduler
            job_def = scheduler.get_job_def("mail.autopilot")
            if job_def is None:
                raise HTTPException(status_code=404, detail="Job 'mail.autopilot' is not registered.")
            sync_payload = None if principal.is_admin else {"user_id": principal.user_id}
            try:
                job_id = await scheduler.enqueue_job(
                    job_def,
                    payload=sync_payload,
                    user_id=principal.user_id,
                )
            except JobAlreadyRunningError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"job_id": job_id, "full_name": "mail.autopilot", "status": "queued"}

        # --- Layer 1 Live Mailbox Primitive REST Parity ---

        @router.get("/accounts/{label}/folders")
        async def list_live_folders(label: str) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            try:
                account, provider = await self._resolve_account_and_provider(label, user_id=principal.user_id)
                folders = await provider.list_folders()  # type: ignore[attr-defined]
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {"account": account["label"], "folders": [asdict(f) for f in folders]}

        @router.post("/accounts/{label}/messages/search")
        async def search_live_messages(label: str, body: FindMessagesRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            try:
                account, provider = await self._resolve_account_and_provider(label, user_id=principal.user_id)
                hits = await provider.find_messages(  # type: ignore[attr-defined]
                    folder=body.folder,
                    query=body.query,
                    from_addr=body.from_addr,
                    to_addr=body.to_addr,
                    subject=body.subject,
                    since=body.since,
                    before=body.before,
                    unread=body.unread,
                    flagged=body.flagged,
                    limit=body.limit,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {
                "trust_boundary": "untrusted_external_email",
                "account": account["label"],
                "messages": [asdict(h) for h in hits],
                "count": len(hits),
            }

        @router.get("/accounts/{label}/messages/{ref:path}/attachments/{index}")
        async def get_live_attachment(
            label: str,
            ref: str,
            index: int,
            offset: int = Query(default=0, ge=0),
            max_chars: int = Query(default=8000, ge=200, le=50000),
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            try:
                return await self._live_fetch_attachment(
                    account_label=label,
                    message_ref=ref,
                    index=index,
                    offset=offset,
                    max_chars=max_chars,
                    user_id=principal.user_id,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @router.post("/accounts/{label}/messages/{ref:path}/labels")
        async def post_live_labels(label: str, ref: str, body: ApplyLabelsRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            try:
                account, provider = await self._resolve_account_and_provider(label, user_id=principal.user_id)
                res = await provider.apply_labels(  # type: ignore[attr-defined]
                    message_ref=ref,
                    add_labels=body.add_labels,
                    remove_labels=body.remove_labels,
                    flag=body.flag,
                    mark_read=body.mark_read,
                )
                await record_audit(
                    self._db,
                    user_id=principal.user_id,
                    actor=principal.actor,
                    module="mail",
                    action="mail.apply_labels",
                    target_type="mail_account",
                    target_id=account["id"],
                    status="ok",
                    detail={"account_label": account["label"], "message_ref": ref, "add": body.add_labels, "remove": body.remove_labels},
                )
                return res
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @router.post("/accounts/{label}/messages/{ref:path}/file")
        async def post_live_file(label: str, ref: str, body: FileMessageRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            try:
                account, provider = await self._resolve_account_and_provider(label, user_id=principal.user_id)
                res = await provider.file_message(  # type: ignore[attr-defined]
                    message_ref=ref,
                    destination_folder=body.destination_folder,
                    mark_read=body.mark_read,
                )
                await record_audit(
                    self._db,
                    user_id=principal.user_id,
                    actor=principal.actor,
                    module="mail",
                    action="mail.file_message",
                    target_type="mail_account",
                    target_id=account["id"],
                    status="ok",
                    detail={"account_label": account["label"], "destination_folder": body.destination_folder},
                )
                return res
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @router.get("/accounts/{label}/messages/{ref:path}")
        async def get_live_message(
            label: str,
            ref: str,
            max_body_chars: int = Query(default=8000, ge=200, le=50000),
        ) -> dict[str, Any]:
            principal = _req_mail_scope("mail:read")
            try:
                account, provider = await self._resolve_account_and_provider(label, user_id=principal.user_id)
                detail = await provider.fetch_message(message_ref=ref, max_body_chars=max_body_chars)  # type: ignore[attr-defined]
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {
                "trust_boundary": "untrusted_external_email",
                "account": account["label"],
                "message": asdict(detail),
            }

        @router.post("/accounts/{label}/drafts")
        async def post_live_draft(label: str, body: ComposeDraftRequest) -> dict[str, Any]:
            principal = _req_mail_scope("mail:write")
            try:
                account, provider = await self._resolve_account_and_provider(label, user_id=principal.user_id)
                res = await provider.compose_draft(  # type: ignore[attr-defined]
                    body_text=body.body_text,
                    to=body.to,
                    cc=body.cc,
                    subject=body.subject,
                    reply_to_ref=body.reply_to_ref,
                    existing_draft_ref=body.existing_draft_ref,
                )
                await record_audit(
                    self._db,
                    user_id=principal.user_id,
                    actor=principal.actor,
                    module="mail",
                    action="mail.compose_draft",
                    target_type="mail_account",
                    target_id=account["id"],
                    status="ok",
                    detail={
                        "account_label": account["label"],
                        "threaded": bool(body.reply_to_ref),
                        "draft_ref": res.get("draft_ref"),
                    },
                )
                return res
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        return router

    async def _resolve_account_and_provider(
        self,
        label_or_id: str,
        *,
        user_id: str,
    ) -> tuple[dict[str, Any], MailProvider]:
        clean = (label_or_id or "").strip()
        row = await self._db.fetchone(
            "SELECT * FROM mail_accounts WHERE user_id = ? AND (label = ? OR id = ?) LIMIT 1",
            (user_id, clean, clean),
        )
        if row is None:
            raise KeyError(f"Mail account {clean!r} not found.")
        return row, self._provider_factory(row, self._secret_store, self._settings)

    async def _live_fetch_attachment(
        self,
        *,
        account_label: str,
        message_ref: str,
        index: int,
        offset: int = 0,
        max_chars: int = 8000,
        user_id: str,
    ) -> dict[str, Any]:
        account, provider = await self._resolve_account_and_provider(account_label, user_id=user_id)
        att = await provider.fetch_attachment(message_ref=message_ref, index=index)  # type: ignore[attr-defined]
        extracted = await extract_attachment_content(
            att.data,
            filename=att.filename,
            content_type=att.content_type,
            offset=offset,
            max_chars=max_chars,
        )
        out: dict[str, Any] = {
            "trust_boundary": "untrusted_external_email",
            "account": account["label"],
            "index": index,
            "filename": att.filename,
            **extracted,
        }
        return out

    async def _run_autopilot_job(self, ctx: JobContext) -> dict[str, Any]:
        target_user_id = (ctx.payload or {}).get("user_id")
        target_account_label = (ctx.payload or {}).get("account")
        clauses = ["enabled = 1"]
        params: list[Any] = []
        if target_user_id:
            clauses.append("user_id = ?")
            params.append(target_user_id)
        if target_account_label:
            clauses.append("(label = ? OR id = ?)")
            params.extend([target_account_label, target_account_label])
        rows = await self._db.fetchall(
            f"SELECT * FROM mail_accounts WHERE {' AND '.join(clauses)} ORDER BY created_at ASC",
            tuple(params),
        )
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        for account in rows:
            try:
                provider = self._provider_factory(account, self._secret_store, self._settings)
                res = await sync_and_triage_account(ctx, account=account, provider=provider)
                results.append(res)
            except Exception as exc:
                logger.exception("Mail autopilot failed for account %s", account["label"])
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

        pruned = await prune_retention_data(
            self._db,
            body_retention_days=self._settings.mail_body_retention_days,
            audit_retention_days=self._settings.audit_retention_days,
            user_id=target_user_id,
        )

        return {
            "accounts_synced": len(results),
            "accounts_failed": len(errors),
            "results": results,
            "errors": errors,
            "retention": pruned,
        }

    async def _run_draft_watcher_job(self, ctx: JobContext) -> dict[str, Any]:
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
        processed: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for account in rows:
            if effective_filing_mode(account, ctx.settings) == "shadow":
                continue
            try:
                provider = self._provider_factory(account, self._secret_store, self._settings)
                items = await process_draft_trigger_folder(
                    self._db,
                    ctx.llm,
                    ctx.settings,
                    account=account,
                    provider=provider,
                )
                processed.extend(items)
            except Exception as exc:
                logger.warning("Draft watcher failed for %s: %s", account["label"], exc)
                errors.append({"label": account["label"], "error": str(exc)[:200]})
        return {
            "accounts_checked": len(rows),
            "drafts_created": len(processed),
            "processed": processed,
            "errors": errors,
        }

    async def _run_backfill_sweep_job(self, ctx: JobContext) -> dict[str, Any]:
        payload = ctx.payload or {}
        target_user_id = payload.get("user_id")
        target_account = payload.get("account")
        clauses = ["enabled = 1"]
        params: list[Any] = []
        if target_user_id:
            clauses.append("user_id = ?")
            params.append(target_user_id)
        if target_account:
            clauses.append("(label = ? OR id = ?)")
            params.extend([str(target_account), str(target_account)])
        rows = await self._db.fetchall(
            f"SELECT * FROM mail_accounts WHERE {' AND '.join(clauses)} ORDER BY created_at ASC",
            tuple(params),
        )
        return await run_backfill_sweep(
            ctx,
            accounts=rows,
            provider_factory=self._provider_factory,
            secret_store=self._secret_store,
        )

    def _prune_device_flows(self) -> None:
        now = time.monotonic()
        stale = [
            fid
            for fid, rec in self._device_flows.items()
            if (now - float(rec.get("created_monotonic") or 0.0)) > float(rec.get("expires_in") or 900) + 120
        ]
        for fid in stale:
            self._device_flows.pop(fid, None)

    async def list_accounts(self, *, user_id: str = ADMIN_USER_ID) -> list[dict[str, Any]]:
        rows = await self._db.fetchall(
            "SELECT * FROM mail_accounts WHERE user_id = ? ORDER BY created_at ASC",
            (user_id,),
        )
        return [
            _public_account(row, default_filing_mode=self._settings.mail_filing_mode)
            for row in rows
        ]

    async def query_items_with_total(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        min_urgency: int | None = None,
        account_id: str | None = None,
        include_dismissed: bool = False,
        sort: MailSortMode = "urgency",
        offset: int = 0,
        limit: int = 50,
        user_id: str = ADMIN_USER_ID,
    ) -> tuple[list[dict[str, Any]], int]:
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
            clauses.append(
                "(m.subject LIKE ? OR m.sender LIKE ? OR m.summary LIKE ? OR m.snippet LIKE ? OR m.body_text LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}"
        count_row = await self._db.fetchone(
            f"SELECT COUNT(*) AS cnt FROM mail_items m {where}",
            tuple(params),
        )
        total_count = int(count_row["cnt"]) if count_row else 0

        order_by = (
            "COALESCE(m.received_at, m.triaged_at) DESC, m.urgency DESC"
            if sort == "newest"
            else "m.urgency DESC, COALESCE(m.received_at, m.triaged_at) DESC"
        )
        rows = await self._db.fetchall(
            f"""
            SELECT m.*,
                   a.label AS account_label,
                   a.provider AS account_provider,
                   a.config_json AS account_config_json,
                   (SELECT COUNT(*) FROM mail_drafts d WHERE d.item_id = m.id) AS draft_count
            FROM mail_items m
            JOIN mail_accounts a ON a.id = m.account_id
            {where}
            ORDER BY {order_by}
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        )
        return [_public_item(r) for r in rows], total_count

    async def query_items(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        min_urgency: int | None = None,
        account_id: str | None = None,
        include_dismissed: bool = False,
        sort: MailSortMode = "urgency",
        offset: int = 0,
        limit: int = 50,
        user_id: str = ADMIN_USER_ID,
    ) -> list[dict[str, Any]]:
        items, _total = await self.query_items_with_total(
            query=query,
            category=category,
            min_urgency=min_urgency,
            account_id=account_id,
            include_dismissed=include_dismissed,
            sort=sort,
            offset=offset,
            limit=limit,
            user_id=user_id,
        )
        return items

    async def get_item_by_id(
        self,
        item_id: str,
        *,
        user_id: str = ADMIN_USER_ID,
    ) -> dict[str, Any] | None:
        row = await self._db.fetchone(
            """
            SELECT m.*,
                   a.label AS account_label,
                   a.provider AS account_provider,
                   a.config_json AS account_config_json,
                   (SELECT COUNT(*) FROM mail_drafts d WHERE d.item_id = m.id) AS draft_count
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

    async def archive_item_by_id(
        self,
        item_id: str,
        *,
        user_id: str = ADMIN_USER_ID,
        actor: str = "pwa",
    ) -> dict[str, Any]:
        item = await self._db.fetchone(
            "SELECT * FROM mail_items WHERE id = ? AND user_id = ?",
            (item_id, user_id),
        )
        if item is None:
            raise LookupError(f"Mail item {item_id!r} not found.")
        account = await self._db.fetchone(
            "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
            (item["account_id"], user_id),
        )
        if account is None:
            raise LookupError(f"Mail account {item['account_id']!r} not found.")
        provider = self._provider_factory(account, self._secret_store, self._settings)
        return await archive_item_externally(
            self._db,
            account=account,
            provider=provider,
            item=item,
            settings=self._settings,
            actor=actor,
        )

    async def run_filing_backfill(
        self,
        *,
        user_id: str = ADMIN_USER_ID,
        account_id: str | None = None,
        include_errors: bool = True,
        limit: int = 50,
        actor: str = "pwa",
    ) -> dict[str, Any]:
        if account_id:
            accounts = await self._db.fetchall(
                "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ? AND enabled = 1",
                (account_id, user_id),
            )
        else:
            accounts = await self._db.fetchall(
                "SELECT * FROM mail_accounts WHERE user_id = ? AND enabled = 1 ORDER BY created_at ASC",
                (user_id,),
            )

        results: list[dict[str, Any]] = []
        total_filed = 0
        total_labeled = 0
        total_errors = 0
        for account in accounts:
            mode = effective_filing_mode(account, self._settings)
            if mode == "shadow":
                results.append(
                    {
                        "account_id": account["id"],
                        "label": account["label"],
                        "mode": mode,
                        "processed": 0,
                        "skipped_shadow": True,
                    }
                )
                continue
            provider = self._provider_factory(account, self._secret_store, self._settings)
            outcomes = await backfill_pending_filing(
                self._db,
                account=account,
                provider=provider,
                settings=self._settings,
                include_errors=include_errors,
                limit=limit,
                actor=actor,
            )
            filed = len([o for o in outcomes if o.get("status") == "filed"])
            labeled = len([o for o in outcomes if o.get("status") in {"labeled", "pending_expiry"}])
            errs = len([o for o in outcomes if o.get("status") == "error"])
            total_filed += filed
            total_labeled += labeled
            total_errors += errs
            results.append(
                {
                    "account_id": account["id"],
                    "label": account["label"],
                    "mode": mode,
                    "processed": len(outcomes),
                    "filed": filed,
                    "labeled": labeled,
                    "errors": errs,
                }
            )
        return {
            "filed": total_filed,
            "labeled": total_labeled,
            "errors": total_errors,
            "accounts": results,
        }

    async def recategorize_item(
        self,
        item_id: str,
        category: MailCategory,
        *,
        apply_to_sender: bool = False,
        apply_retroactively: bool = True,
        refile: bool = True,
        user_id: str = ADMIN_USER_ID,
        actor: str = "pwa",
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int, dict[str, Any] | None]:
        existing = await self.get_item_by_id(item_id, user_id=user_id)
        if existing is None:
            return None, None, 0, None
        old_category = existing["category"]
        await self._db.execute(
            """
            UPDATE mail_items
            SET category = ?,
                confidence = 1.0,
                filing_status = CASE WHEN filing_status = 'skipped' THEN 'skipped' ELSE 'pending' END,
                filing_error = NULL
            WHERE id = ? AND user_id = ?
            """,
            (category, item_id, user_id),
        )
        created_rule: dict[str, Any] | None = None
        retro_count = 0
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
                if apply_retroactively:
                    retro_ids = await apply_rule_retroactively(
                        self._db, created_rule, user_id=user_id
                    )
                    retro_count = len(retro_ids)

        filing_outcome: dict[str, Any] | None = None
        if refile:
            account = await self._db.fetchone(
                "SELECT * FROM mail_accounts WHERE id = ? AND user_id = ?",
                (existing["account_id"], user_id),
            )
            if account is not None and effective_filing_mode(account, self._settings) != "shadow":
                raw_item = await self._db.fetchone(
                    "SELECT * FROM mail_items WHERE id = ? AND user_id = ?",
                    (item_id, user_id),
                )
                if raw_item is not None:
                    try:
                        provider = self._provider_factory(account, self._secret_store, self._settings)
                        filing_outcome = await apply_filing_for_item(
                            self._db,
                            account=account,
                            provider=provider,
                            item=raw_item,
                            settings=self._settings,
                        )
                    except Exception as exc:
                        filing_outcome = {"item_id": item_id, "status": "error", "error": str(exc)}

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
                "retroactive_count": retro_count,
                "rule_id": created_rule["id"] if created_rule else None,
                "filing_status": filing_outcome.get("status") if filing_outcome else None,
                "subject": existing.get("subject"),
                "sender": existing.get("sender"),
            },
        )
        return (
            await self.get_item_by_id(item_id, user_id=user_id),
            created_rule,
            retro_count,
            filing_outcome,
        )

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

    # --- Layer 1 Option-1 Tool Handlers ---

    async def _tool_list_accounts(self, _args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return {"accounts": await self.list_accounts(user_id=principal.user_id)}

    async def _tool_list_folders(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        account, provider = await self._resolve_account_and_provider(
            str(args["account"]),
            user_id=principal.user_id,
        )
        folders = await provider.list_folders()  # type: ignore[attr-defined]
        return {"account": account["label"], "folders": [asdict(f) for f in folders]}

    async def _tool_find_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        account, provider = await self._resolve_account_and_provider(
            str(args["account"]),
            user_id=principal.user_id,
        )
        hits = await provider.find_messages(  # type: ignore[attr-defined]
            folder=args.get("folder"),
            query=args.get("query"),
            from_addr=args.get("from_addr"),
            to_addr=args.get("to_addr"),
            subject=args.get("subject"),
            since=args.get("since"),
            before=args.get("before"),
            unread=args.get("unread"),
            flagged=args.get("flagged"),
            limit=int(args.get("limit", 25)),
        )
        return {
            "trust_boundary": "untrusted_external_email",
            "account": account["label"],
            "messages": [asdict(h) for h in hits],
            "count": len(hits),
        }

    async def _tool_fetch_message(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        account, provider = await self._resolve_account_and_provider(
            str(args["account"]),
            user_id=principal.user_id,
        )
        detail = await provider.fetch_message(  # type: ignore[attr-defined]
            message_ref=str(args["message_ref"]),
            max_body_chars=int(args.get("max_body_chars", 8000)),
        )
        return {
            "trust_boundary": "untrusted_external_email",
            "account": account["label"],
            "message": asdict(detail),
        }

    async def _tool_fetch_attachment(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return await self._live_fetch_attachment(
            account_label=str(args["account"]),
            message_ref=str(args["message_ref"]),
            index=int(args["index"]),
            offset=int(args.get("offset", 0)),
            max_chars=int(args.get("max_chars", 8000)),
            user_id=principal.user_id,
        )

    async def _tool_apply_labels(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        account, provider = await self._resolve_account_and_provider(
            str(args["account"]),
            user_id=principal.user_id,
        )
        res = await provider.apply_labels(  # type: ignore[attr-defined]
            message_ref=str(args["message_ref"]),
            add_labels=args.get("add_labels"),
            remove_labels=args.get("remove_labels"),
            flag=args.get("flag"),
            mark_read=args.get("mark_read"),
        )
        return {"account": account["label"], **res}

    async def _tool_file_message(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        account, provider = await self._resolve_account_and_provider(
            str(args["account"]),
            user_id=principal.user_id,
        )
        res = await provider.file_message(  # type: ignore[attr-defined]
            message_ref=str(args["message_ref"]),
            destination_folder=str(args["destination_folder"]),
            mark_read=args.get("mark_read"),
        )
        return {"account": account["label"], **res}

    async def _tool_compose_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        account, provider = await self._resolve_account_and_provider(
            str(args["account"]),
            user_id=principal.user_id,
        )
        res = await provider.compose_draft(  # type: ignore[attr-defined]
            body_text=str(args["body_text"]),
            to=args.get("to"),
            cc=args.get("cc"),
            subject=args.get("subject"),
            reply_to_ref=args.get("reply_to_ref"),
            existing_draft_ref=args.get("existing_draft_ref"),
        )
        return {"account": account["label"], **res}

    async def _tool_list_rules(self, _args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        return {"rules": await list_rules(self._db, user_id=principal.user_id)}

    async def _tool_set_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        rule = await upsert_rule(
            self._db,
            user_id=principal.user_id,
            match_type=args["match_type"],
            pattern=str(args["pattern"]),
            category=args["category"],
            source="mcp",
            enabled=bool(args.get("enabled", True)),
        )
        retro_count = 0
        if args.get("apply_retroactively", True) and rule.get("enabled", True):
            retro_ids = await apply_rule_retroactively(self._db, rule, user_id=principal.user_id)
            retro_count = len(retro_ids)
        return {"rule": rule, "retroactive_count": retro_count}

    async def _tool_run_autopilot(self, args: dict[str, Any]) -> dict[str, Any]:
        principal = require_principal()
        scheduler = self._scheduler_getter() if self._scheduler_getter else None
        if scheduler is None:
            return {"error": "Scheduler is unavailable."}
        job_def = scheduler.get_job_def("mail.autopilot")
        if job_def is None:
            return {"error": "Job 'mail.autopilot' is not registered."}
        payload: dict[str, Any] = {}
        if not principal.is_admin:
            payload["user_id"] = principal.user_id
        if args.get("account"):
            payload["account"] = str(args["account"]).strip()
        try:
            job_id = await scheduler.enqueue_job(
                job_def,
                payload=payload or None,
                user_id=principal.user_id,
            )
        except JobAlreadyRunningError as exc:
            return {"status": "already_running", "detail": str(exc)}
        return {"status": "queued", "job_id": job_id, "full_name": "mail.autopilot"}
