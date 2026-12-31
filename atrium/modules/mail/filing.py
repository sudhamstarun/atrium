"""Safe 3-mode mail filing planner, executor, and 15-minute OTP auto-expiry sweep."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from atrium.config import Settings
from atrium.core.approvals import record_audit
from atrium.core.auth import ADMIN_USER_ID
from atrium.core.db import Database, utc_now_iso
from atrium.modules.mail.providers.base import FilingAction, FilingResult, FolderFeedbackMove
from atrium.modules.mail.rules import apply_rule_retroactively, upsert_rule

logger = logging.getLogger(__name__)

BUCKET_SUFFIXES: dict[str, str] = {
    "needs_attention": "Attention",
    "security_otp": "Security",
    "finance": "Finance",
    "deliveries": "Deliveries",
    "jobs": "Jobs",
    "reading": "Reading",
    "noise": "Noise",
    "paper_trail": "Paper Trail",
}

# Active categories exposed as Outlook Master Categories & nested Atrium folders.
ACTIVE_TAG_CATEGORIES: tuple[str, ...] = (
    "needs_attention",
    "security_otp",
    "finance",
    "deliveries",
    "jobs",
    "reading",
    "noise",
)

# Official Microsoft Graph Outlook categoryColor presets.
OUTLOOK_CATEGORY_COLORS: dict[str, str] = {
    "needs_attention": "preset0",  # Red
    "security_otp": "preset3",     # Yellow
    "finance": "preset4",          # Green
    "deliveries": "preset7",       # Blue
    "jobs": "preset5",             # Teal
    "reading": "preset8",          # Purple
    "paper_trail": "preset7",      # Blue (legacy)
    "noise": "preset12",           # Gray
}

# Categories safe to auto-learn sender rules from when user drags emails in Apple Mail / Outlook.
# Excludes security_otp because OTPs often share senders with abnormal security alerts.
LEARNABLE_FEEDBACK_CATEGORIES: frozenset[str] = frozenset(
    {"needs_attention", "finance", "deliveries", "jobs", "reading", "noise", "paper_trail"}
)


def master_category_definitions(label_prefix: str = "Atrium") -> list[dict[str, str]]:
    """Return the Outlook Master Category display names & color presets for `label_prefix`."""
    prefix = (label_prefix or "Atrium").strip() or "Atrium"
    return [
        {
            "displayName": f"{prefix}: {BUCKET_SUFFIXES[cat]}",
            "color": OUTLOOK_CATEGORY_COLORS[cat],
        }
        for cat in ACTIVE_TAG_CATEGORIES
    ]


# Minimal 4-folder layout mapping (identical flat top-level folders across Gmail & Outlook).
# Internal SQLite categories remain granular for rules & future jobs.
MINIMAL_FOLDER_MAP: dict[str, str] = {
    "needs_attention": "INBOX",
    "security_otp": "Archive",
    "finance": "Records",
    "deliveries": "Records",
    "paper_trail": "Records",
    "reading": "Reading",
    "jobs": "Reading",
    "noise": "Archive",
}

# Canonical category learned when user manually moves an email into a minimal flat folder.
MINIMAL_FEEDBACK_MAP: dict[str, str] = {
    "finance": "Records",
    "reading": "Reading",
    "noise": "Noise",
}


def feedback_folder_map(label_prefix: str = "Atrium", *, layout: str = "atrium") -> dict[str, str]:
    """Return `{category: label}` for feedback-monitored folders."""
    if layout == "minimal":
        return dict(MINIMAL_FEEDBACK_MAP)
    prefix = (label_prefix or "Atrium").strip() or "Atrium"
    return {cat: f"{prefix}/{BUCKET_SUFFIXES[cat]}" for cat in ACTIVE_TAG_CATEGORIES}


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def plan_filing_action(
    *,
    category: str,
    confidence: float,
    received_at: str | None,
    filing_mode: str,
    min_confidence: float = 0.80,
    otp_expiry_minutes: int = 15,
    label_prefix: str = "Atrium",
    now: datetime | None = None,
    urgency: int = 1,
    flag_min_urgency: int = 4,
    nested_folders: bool = False,
    previous_label: str | None = None,
    internet_msg_id: str | None = None,
    layout: str = "atrium",
) -> FilingAction:
    """Pure planner mapping triage classification + mode to a safe reversible FilingAction.

    Hard safety invariants:
    - Any confidence < min_confidence (or unknown category) is coerced to `needs_attention`
      and NEVER archived out of INBOX.
    - `shadow` mode performs zero external mailbox writes.
    - `label_only` mode applies labels/categories without archiving or marking read.
    - `security_otp` stays in INBOX during the grace window (`pending_expiry`), then archives
      + marks read once older than `otp_expiry_minutes`.
    """
    effective_category = category if (category in BUCKET_SUFFIXES and confidence >= min_confidence) else "needs_attention"
    suffix = BUCKET_SUFFIXES[effective_category]
    prefix = (label_prefix or "Atrium").strip() or "Atrium"
    is_minimal = layout == "minimal"
    if is_minimal:
        label = MINIMAL_FOLDER_MAP[effective_category]
        folder_name = label
        parent_folder = None
        child_folder = None
        use_nested = False
    else:
        label = f"{prefix}/{suffix}"
        folder_name = f"{prefix} - {suffix}"
        parent_folder = prefix
        child_folder = suffix
        use_nested = nested_folders
    color = OUTLOOK_CATEGORY_COLORS.get(effective_category, "preset12")
    should_flag = effective_category == "needs_attention" and int(urgency or 1) >= int(flag_min_urgency)

    common = {
        "label": label,
        "folder_name": folder_name,
        "category_color": color,
        "parent_folder": parent_folder,
        "child_folder": child_folder,
        "nested_folder": use_nested,
        "previous_label": previous_label if previous_label and previous_label != label else None,
        "internet_msg_id": internet_msg_id,
    }

    if filing_mode == "shadow":
        return FilingAction(
            **common,
            archive_from_inbox=False,
            mark_read=False,
            next_status="shadow",
            apply_external=False,
            flag_important=False,
        )

    if filing_mode == "label_only":
        return FilingAction(
            **common,
            archive_from_inbox=False,
            mark_read=False,
            next_status="labeled",
            apply_external=True,
            flag_important=should_flag,
        )

    # auto_file mode
    if effective_category == "needs_attention":
        return FilingAction(
            **common,
            archive_from_inbox=False,
            mark_read=False,
            next_status="labeled",
            apply_external=True,
            flag_important=should_flag,
        )

    if effective_category == "security_otp":
        ref_now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        rec_dt = parse_iso_datetime(received_at)
        expired = rec_dt is not None and rec_dt <= (ref_now - timedelta(minutes=otp_expiry_minutes))
        if expired:
            return FilingAction(
                **common,
                archive_from_inbox=True,
                mark_read=True,
                next_status="filed",
                apply_external=True,
                flag_important=False,
            )
        return FilingAction(
            **common,
            archive_from_inbox=False,
            mark_read=False,
            next_status="pending_expiry",
            apply_external=True,
            flag_important=False,
        )

    if effective_category == "noise":
        return FilingAction(
            **common,
            archive_from_inbox=True,
            mark_read=True,
            next_status="filed",
            apply_external=True,
            flag_important=False,
        )

    # finance, deliveries, jobs, reading & legacy paper_trail: archive unread into nested folder
    return FilingAction(
        **common,
        archive_from_inbox=True,
        mark_read=False,
        next_status="filed",
        apply_external=True,
        flag_important=False,
    )


def _load_account_config(account: dict[str, Any]) -> dict[str, Any]:
    raw = account.get("config_json") or "{}"
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


async def _persist_account_filing_meta(
    db: Database,
    account: dict[str, Any],
    *,
    folder_ids: dict[str, str] | None = None,
    master_categories_synced: bool | None = None,
) -> None:
    cfg = _load_account_config(account)
    changed = False
    if folder_ids:
        existing = cfg.get("folder_ids")
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(folder_ids)
        cfg["folder_ids"] = merged
        changed = True
    if master_categories_synced is not None:
        cfg["master_categories_synced"] = bool(master_categories_synced)
        changed = True
    if not changed:
        return
    encoded = json.dumps(cfg)
    await db.execute(
        "UPDATE mail_accounts SET config_json = ? WHERE id = ?",
        (encoded, account["id"]),
    )
    account["config_json"] = encoded


def effective_filing_mode(account: dict[str, Any], settings: Settings) -> str:
    """Resolve per-account filing_mode override or fall back to global settings."""
    override = (account.get("filing_mode") or "").strip()
    if override in {"shadow", "label_only", "auto_file"}:
        return override
    return settings.mail_filing_mode


async def apply_filing_for_item(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    item: dict[str, Any],
    settings: Settings,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Plan and safely apply filing for a single persisted `mail_items` row."""
    filing_mode = effective_filing_mode(account, settings)
    action = plan_filing_action(
        category=str(item.get("category") or "needs_attention"),
        confidence=float(item.get("confidence") if item.get("confidence") is not None else 0.0),
        received_at=item.get("received_at") or item.get("triaged_at"),
        filing_mode=filing_mode,
        min_confidence=settings.mail_min_confidence,
        otp_expiry_minutes=settings.mail_otp_expiry_minutes,
        label_prefix=settings.mail_label_prefix,
        now=now,
        urgency=int(item.get("urgency") or 1),
        flag_min_urgency=settings.mail_flag_min_urgency,
        nested_folders=settings.mail_nested_outlook_folders,
        previous_label=item.get("filed_label"),
        internet_msg_id=item.get("internet_msg_id"),
        layout=settings.mail_layout,
    )

    if not action.apply_external:
        await db.execute(
            "UPDATE mail_items SET filing_status = ?, filing_error = NULL WHERE id = ?",
            (action.next_status, item["id"]),
        )
        return {
            "item_id": item["id"],
            "status": action.next_status,
            "label": action.label,
            "archive_from_inbox": False,
        }

    apply_fn = getattr(provider, "apply_filing", None)
    if apply_fn is None:
        await db.execute(
            "UPDATE mail_items SET filing_status = 'skipped', filing_error = NULL WHERE id = ?",
            (item["id"],),
        )
        return {"item_id": item["id"], "status": "skipped", "label": action.label}

    # Fail closed for legacy IMAP rows lacking UIDVALIDITY: never substitute the current cursor epoch.
    uidvalidity = item.get("uidvalidity")
    if account.get("provider") == "imap" and uidvalidity is None:
        await db.execute(
            "UPDATE mail_items SET filing_status = 'skipped', filing_error = NULL WHERE id = ?",
            (item["id"],),
        )
        return {
            "item_id": item["id"],
            "status": "skipped",
            "label": action.label,
            "reason": "missing_uidvalidity",
        }

    cfg = _load_account_config(account)
    folder_ids = cfg.get("folder_ids") if isinstance(cfg.get("folder_ids"), dict) else {}

    try:
        # Ensure Outlook color-coded Master Categories exist once per account.
        ensure_cats_fn = getattr(provider, "ensure_master_categories", None)
        if ensure_cats_fn is not None and not cfg.get("master_categories_synced"):
            try:
                await ensure_cats_fn(master_category_definitions(settings.mail_label_prefix))
                await _persist_account_filing_meta(db, account, master_categories_synced=True)
            except Exception as exc:
                logger.warning("Could not sync Outlook master categories for %s: %s", account["label"], exc)
                if "403" in str(exc) or "ErrorAccessDenied" in str(exc):
                    # Missing MailboxSettings.ReadWrite; don't retry on every single message.
                    await _persist_account_filing_meta(db, account, master_categories_synced=True)

        result: FilingResult | None = await apply_fn(
            external_id=str(item["external_id"]),
            action=action,
            expected_uidvalidity=int(uidvalidity) if uidvalidity is not None else None,
            folder_ids=folder_ids,
        )
        if result and (result.folder_ids or result.master_categories_synced is not None):
            await _persist_account_filing_meta(
                db,
                account,
                folder_ids=result.folder_ids,
                master_categories_synced=result.master_categories_synced,
            )

        new_external_id = (
            result.moved_external_id
            if (result and result.moved_external_id and result.moved_external_id != str(item["external_id"]))
            else None
        )
        final_status = result.status if (result and result.status) else action.next_status
        filed_at = utc_now_iso() if final_status == "filed" else None
        if new_external_id is not None:
            await db.execute(
                """
                UPDATE mail_items
                SET external_id = ?, filing_status = ?, filed_label = ?, filed_at = COALESCE(?, filed_at), filing_error = NULL
                WHERE id = ?
                """,
                (new_external_id, final_status, action.label, filed_at, item["id"]),
            )
        else:
            await db.execute(
                """
                UPDATE mail_items
                SET filing_status = ?, filed_label = ?, filed_at = COALESCE(?, filed_at), filing_error = NULL
                WHERE id = ?
                """,
                (final_status, action.label, filed_at, item["id"]),
            )
        audit_action = "mail.filed" if action.archive_from_inbox else "mail.labeled"
        audit_detail: dict[str, Any] = {
            "account_id": account["id"],
            "account_label": account["label"],
            "mode": filing_mode,
            "category": item.get("category"),
            "label": action.label,
            "folder_name": action.folder_name,
            "archive_from_inbox": action.archive_from_inbox,
            "mark_read": action.mark_read,
            "filing_status": final_status,
        }
        if new_external_id is not None:
            audit_detail["moved_external_id"] = new_external_id
        owner_id = str(item.get("user_id") or account.get("user_id") or ADMIN_USER_ID)
        await record_audit(
            db,
            user_id=owner_id,
            actor="scheduler",
            module="mail",
            action=audit_action,
            target_type="mail_item",
            target_id=item["id"],
            status="ok",
            detail=audit_detail,
        )
        return {
            "item_id": item["id"],
            "status": final_status,
            "label": action.label,
            "archive_from_inbox": action.archive_from_inbox,
        }
    except Exception as exc:
        err_msg = str(exc)
        logger.warning("Filing failed for mail_item %s (%s): %s", item["id"], account["label"], err_msg)
        await db.execute(
            "UPDATE mail_items SET filing_status = 'error', filing_error = ? WHERE id = ?",
            (err_msg, item["id"]),
        )
        owner_id = str(item.get("user_id") or account.get("user_id") or ADMIN_USER_ID)
        await record_audit(
            db,
            user_id=owner_id,
            actor="scheduler",
            module="mail",
            action="mail.filing_error",
            target_type="mail_item",
            target_id=item["id"],
            status="error",
            detail={
                "account_id": account["id"],
                "account_label": account["label"],
                "mode": filing_mode,
                "error": err_msg,
            },
        )
        return {"item_id": item["id"], "status": "error", "error": err_msg}


async def apply_filing_batch_for_items(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    items: list[dict[str, Any]],
    settings: Settings,
    now: datetime | None = None,
    actor: str = "scheduler",
) -> list[dict[str, Any]]:
    """Apply filing for multiple items, reusing a single IMAP session when supported."""
    if not items:
        return []

    batch_fn = getattr(provider, "apply_filing_batch", None)
    if batch_fn is None:
        outcomes: list[dict[str, Any]] = []
        for item in items:
            outcomes.append(
                await apply_filing_for_item(
                    db,
                    account=account,
                    provider=provider,
                    item=item,
                    settings=settings,
                    now=now,
                )
            )
        return outcomes

    filing_mode = effective_filing_mode(account, settings)
    outcomes_by_id: dict[str, dict[str, Any]] = {}
    batch_entries: list[dict[str, Any]] = []
    item_by_id: dict[str, dict[str, Any]] = {}
    action_by_id: dict[str, FilingAction] = {}

    for item in items:
        item_id = str(item["id"])
        item_by_id[item_id] = item
        action = plan_filing_action(
            category=str(item.get("category") or "needs_attention"),
            confidence=float(item.get("confidence") if item.get("confidence") is not None else 0.0),
            received_at=item.get("received_at") or item.get("triaged_at"),
            filing_mode=filing_mode,
            min_confidence=settings.mail_min_confidence,
            otp_expiry_minutes=settings.mail_otp_expiry_minutes,
            label_prefix=settings.mail_label_prefix,
            now=now,
            urgency=int(item.get("urgency") or 1),
            flag_min_urgency=settings.mail_flag_min_urgency,
            nested_folders=settings.mail_nested_outlook_folders,
            previous_label=item.get("filed_label"),
            internet_msg_id=item.get("internet_msg_id"),
            layout=settings.mail_layout,
        )
        action_by_id[item_id] = action
        if not action.apply_external:
            await db.execute(
                "UPDATE mail_items SET filing_status = ?, filing_error = NULL WHERE id = ?",
                (action.next_status, item_id),
            )
            outcomes_by_id[item_id] = {
                "item_id": item_id,
                "status": action.next_status,
                "label": action.label,
                "archive_from_inbox": False,
            }
            continue

        uidvalidity = item.get("uidvalidity")
        if account.get("provider") == "imap" and uidvalidity is None:
            await db.execute(
                "UPDATE mail_items SET filing_status = 'skipped', filing_error = NULL WHERE id = ?",
                (item_id,),
            )
            outcomes_by_id[item_id] = {
                "item_id": item_id,
                "status": "skipped",
                "label": action.label,
                "reason": "missing_uidvalidity",
            }
            continue

        batch_entries.append(
            {
                "item_id": item_id,
                "external_id": str(item["external_id"]),
                "action": action,
                "expected_uidvalidity": int(uidvalidity) if uidvalidity is not None else None,
            }
        )

    if batch_entries:
        batch_results = await batch_fn(entries=batch_entries)
        for entry in batch_entries:
            item_id = entry["item_id"]
            item = item_by_id[item_id]
            action = action_by_id[item_id]
            owner_id = str(item.get("user_id") or account.get("user_id") or ADMIN_USER_ID)
            res = batch_results.get(item_id)
            if isinstance(res, Exception) or res is None:
                err_msg = str(res) if res is not None else "Filing returned no result."
                logger.warning("Batch filing failed for mail_item %s (%s): %s", item_id, account["label"], err_msg)
                await db.execute(
                    "UPDATE mail_items SET filing_status = 'error', filing_error = ? WHERE id = ?",
                    (err_msg, item_id),
                )
                await record_audit(
                    db,
                    user_id=owner_id,
                    actor=actor,
                    module="mail",
                    action="mail.filing_error",
                    target_type="mail_item",
                    target_id=item_id,
                    status="error",
                    detail={
                        "account_id": account["id"],
                        "account_label": account["label"],
                        "mode": filing_mode,
                        "error": err_msg,
                    },
                )
                outcomes_by_id[item_id] = {"item_id": item_id, "status": "error", "error": err_msg}
                continue

            if res.folder_ids or res.master_categories_synced is not None:
                await _persist_account_filing_meta(
                    db,
                    account,
                    folder_ids=res.folder_ids,
                    master_categories_synced=res.master_categories_synced,
                )
            final_status = res.status or action.next_status
            filed_at = utc_now_iso() if final_status == "filed" else None
            new_external_id = (
                res.moved_external_id
                if (res.moved_external_id and res.moved_external_id != str(item["external_id"]))
                else None
            )
            if new_external_id is not None:
                await db.execute(
                    """
                    UPDATE mail_items
                    SET external_id = ?, filing_status = ?, filed_label = ?, filed_at = COALESCE(?, filed_at), filing_error = NULL
                    WHERE id = ?
                    """,
                    (new_external_id, final_status, action.label, filed_at, item_id),
                )
            else:
                await db.execute(
                    """
                    UPDATE mail_items
                    SET filing_status = ?, filed_label = ?, filed_at = COALESCE(?, filed_at), filing_error = NULL
                    WHERE id = ?
                    """,
                    (final_status, action.label, filed_at, item_id),
                )
            audit_action = "mail.filed" if action.archive_from_inbox else "mail.labeled"
            await record_audit(
                db,
                user_id=owner_id,
                actor=actor,
                module="mail",
                action=audit_action,
                target_type="mail_item",
                target_id=item_id,
                status="ok",
                detail={
                    "account_id": account["id"],
                    "account_label": account["label"],
                    "mode": filing_mode,
                    "category": item.get("category"),
                    "label": action.label,
                    "folder_name": action.folder_name,
                    "archive_from_inbox": action.archive_from_inbox,
                    "mark_read": action.mark_read,
                    "filing_status": final_status,
                },
            )
            outcomes_by_id[item_id] = {
                "item_id": item_id,
                "status": final_status,
                "label": action.label,
                "archive_from_inbox": action.archive_from_inbox,
            }

    return [outcomes_by_id[str(it["id"])] for it in items if str(it["id"]) in outcomes_by_id]


async def backfill_pending_filing(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    settings: Settings,
    include_errors: bool = True,
    limit: int = 50,
    actor: str = "pwa",
) -> list[dict[str, Any]]:
    """Apply filing to existing `pending`, `shadow`, or `error` items for an account."""
    filing_mode = effective_filing_mode(account, settings)
    if filing_mode == "shadow":
        return []
    statuses = ["pending", "shadow"] + (["error"] if include_errors else [])
    placeholders = ", ".join("?" for _ in statuses)
    owner_id = str(account.get("user_id") or ADMIN_USER_ID)
    rows = await db.fetchall(
        f"""
        SELECT * FROM mail_items
        WHERE account_id = ?
          AND user_id = ?
          AND dismissed = 0
          AND filing_status IN ({placeholders})
        ORDER BY COALESCE(received_at, triaged_at) DESC
        LIMIT ?
        """,
        (account["id"], owner_id, *statuses, limit),
    )
    return await apply_filing_batch_for_items(
        db,
        account=account,
        provider=provider,
        items=rows,
        settings=settings,
        actor=actor,
    )


async def archive_item_externally(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    item: dict[str, Any],
    settings: Settings,
    actor: str = "pwa",
) -> dict[str, Any]:
    """Explicitly archive + mark-read a dismissed email on the external provider (opt-in)."""
    apply_fn = getattr(provider, "apply_filing", None)
    if apply_fn is None:
        return {"item_id": item["id"], "status": "skipped", "reason": "unsupported"}

    cat = str(item.get("category") or "needs_attention")
    suffix = BUCKET_SUFFIXES.get(cat, "Attention")
    prefix = (settings.mail_label_prefix or "Atrium").strip() or "Atrium"
    action = FilingAction(
        label=f"{prefix}/{suffix}",
        folder_name=f"{prefix} - {suffix}",
        archive_from_inbox=True,
        mark_read=True,
        next_status="filed",
        apply_external=True,
    )
    uidvalidity = item.get("uidvalidity")
    if account.get("provider") == "imap" and uidvalidity is None:
        return {"item_id": item["id"], "status": "skipped", "reason": "missing_uidvalidity"}

    cfg = _load_account_config(account)
    folder_ids = cfg.get("folder_ids") if isinstance(cfg.get("folder_ids"), dict) else {}
    result: FilingResult | None = await apply_fn(
        external_id=str(item["external_id"]),
        action=action,
        expected_uidvalidity=int(uidvalidity) if uidvalidity is not None else None,
        folder_ids=folder_ids,
    )
    if result and result.folder_ids:
        await _persist_account_filing_meta(db, account, folder_ids=result.folder_ids)
    new_ext = (
        result.moved_external_id
        if (result and result.moved_external_id and result.moved_external_id != str(item["external_id"]))
        else None
    )
    filed_at = utc_now_iso()
    if new_ext is not None:
        await db.execute(
            "UPDATE mail_items SET external_id = ?, filing_status = 'filed', filed_at = COALESCE(filed_at, ?), filing_error = NULL WHERE id = ?",
            (new_ext, filed_at, item["id"]),
        )
    else:
        await db.execute(
            "UPDATE mail_items SET filing_status = 'filed', filed_at = COALESCE(filed_at, ?), filing_error = NULL WHERE id = ?",
            (filed_at, item["id"]),
        )
    owner_id = str(item.get("user_id") or account.get("user_id") or ADMIN_USER_ID)
    await record_audit(
        db,
        user_id=owner_id,
        actor=actor,
        module="mail",
        action="mail.archived_on_dismiss",
        target_type="mail_item",
        target_id=item["id"],
        status="ok",
        detail={"account_id": account["id"], "label": action.label, "folder_name": action.folder_name},
    )
    return {"item_id": item["id"], "status": "filed", "label": action.label}


async def sweep_expired_otp_items(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    settings: Settings,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Archive `security_otp` emails whose grace window has elapsed (auto_file mode only)."""
    if effective_filing_mode(account, settings) != "auto_file":
        return []

    ref_now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(minutes=settings.mail_otp_expiry_minutes)

    owner_id = str(account.get("user_id") or ADMIN_USER_ID)
    rows = await db.fetchall(
        """
        SELECT * FROM mail_items
        WHERE account_id = ?
          AND user_id = ?
          AND category = 'security_otp'
          AND filing_status = 'pending_expiry'
        ORDER BY COALESCE(received_at, triaged_at) ASC
        """,
        (account["id"], owner_id),
    )

    expired_rows: list[dict[str, Any]] = []
    for row in rows:
        rec_dt = parse_iso_datetime(row.get("received_at") or row.get("triaged_at"))
        if rec_dt is None or rec_dt > cutoff:
            continue
        expired_rows.append(row)

    return await apply_filing_batch_for_items(
        db,
        account=account,
        provider=provider,
        items=expired_rows,
        settings=settings,
        now=ref_now,
    )


async def sync_folder_feedback(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    settings: Settings,
) -> list[dict[str, Any]]:
    """Detect user drag-and-drop moves into Atrium folders inside Apple Mail / Outlook
    and automatically learn deterministic sender rules."""
    if not settings.mail_auto_learn_moves:
        return []
    if effective_filing_mode(account, settings) == "shadow":
        return []
    scan_fn = getattr(provider, "scan_folder_feedback", None)
    if scan_fn is None:
        return []

    owner_id = str(account.get("user_id") or ADMIN_USER_ID)
    known_rows = await db.fetchall(
        """
        SELECT id, external_id, internet_msg_id, sender, sender_email, category, filed_label
        FROM mail_items
        WHERE account_id = ? AND user_id = ?
        ORDER BY COALESCE(received_at, triaged_at) DESC
        LIMIT 300
        """,
        (account["id"], owner_id),
    )
    if not known_rows:
        return []

    cfg = _load_account_config(account)
    folder_ids = cfg.get("folder_ids") if isinstance(cfg.get("folder_ids"), dict) else {}
    fmap = feedback_folder_map(settings.mail_label_prefix, layout=settings.mail_layout)

    try:
        moves: list[FolderFeedbackMove] = await scan_fn(
            folder_map=fmap,
            known_items=known_rows,
            folder_ids=folder_ids,
            label_prefix=settings.mail_label_prefix,
        )
    except Exception as exc:
        logger.warning("Folder feedback scan failed for %s: %s", account["label"], exc)
        return []

    by_id = {str(r["id"]): r for r in known_rows}
    learned: list[dict[str, Any]] = []
    for move in moves:
        row = by_id.get(move.item_id)
        if row is None:
            continue
        if move.new_category not in LEARNABLE_FEEDBACK_CATEGORIES:
            continue
        if row["category"] == move.new_category:
            continue
        # Only learn when a message that Atrium ALREADY filed into a specific label
        # was moved elsewhere — never misread stale leftover labels on freshly re-triaged rows.
        prev_label = (row.get("filed_label") or "").strip()
        if not prev_label or prev_label == move.new_label:
            continue

        # In minimal layout, `Noise` is a drop-box: learn the rule, then sweep the email to Archive.
        final_label = move.new_label
        final_ext_id = move.moved_external_id or str(row["external_id"])
        if (
            settings.mail_layout == "minimal"
            and move.new_category == "noise"
            and move.new_label == "Noise"
            and move.message_ref
        ):
            file_fn = getattr(provider, "file_message", None)
            if file_fn is not None:
                try:
                    moved = await file_fn(
                        message_ref=move.message_ref,
                        destination_folder="Archive",
                    )
                    final_label = "Archive"
                    if isinstance(moved, dict) and moved.get("message_ref") and account["provider"] == "ms_graph":
                        final_ext_id = str(moved["message_ref"])
                except Exception as exc:
                    logger.warning(
                        "Failed sweeping Noise drop-box item %s to Archive for %s: %s",
                        row["id"],
                        account["label"],
                        exc,
                    )

        # Update local mail_items row to match the final destination folder.
        if final_ext_id and final_ext_id != str(row["external_id"]):
            await db.execute(
                """
                UPDATE mail_items
                SET external_id = ?, category = ?, confidence = 1.0, filed_label = ?,
                    filing_status = 'filed', filing_error = NULL
                WHERE id = ? AND user_id = ?
                """,
                (final_ext_id, move.new_category, final_label, row["id"], owner_id),
            )
        else:
            await db.execute(
                """
                UPDATE mail_items
                SET category = ?, confidence = 1.0, filed_label = ?,
                    filing_status = 'filed', filing_error = NULL
                WHERE id = ? AND user_id = ?
                """,
                (move.new_category, final_label, row["id"], owner_id),
            )

        rule_created = None
        retro_count = 0
        sender_email = (row.get("sender_email") or "").strip().lower()
        if sender_email:
            rule_created = await upsert_rule(
                db,
                user_id=owner_id,
                match_type="sender_email",
                pattern=sender_email,
                category=move.new_category,  # type: ignore[arg-type]
                source="mailbox_move",
            )
            retro_ids = await apply_rule_retroactively(db, rule_created, user_id=owner_id)
            retro_count = len(retro_ids)

        await record_audit(
            db,
            user_id=owner_id,
            actor="mailbox_move",
            module="mail",
            action="mail.learned_from_move",
            target_type="mail_item",
            target_id=row["id"],
            status="ok",
            detail={
                "account_label": account["label"],
                "old_category": row["category"],
                "new_category": move.new_category,
                "sender_email": sender_email or None,
                "rule_id": rule_created["id"] if rule_created else None,
                "retroactive_count": retro_count,
            },
        )
        learned.append(
            {
                "item_id": row["id"],
                "sender_email": sender_email,
                "old_category": row["category"],
                "new_category": move.new_category,
                "rule_id": rule_created["id"] if rule_created else None,
            }
        )
    return learned


async def prune_retention_data(
    db: Database,
    *,
    body_retention_days: int = 30,
    audit_retention_days: int = 90,
    user_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Bounded SQLite retention pruning for long-running 24/7 Mac Studio operation."""
    ref_now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    body_cutoff = (ref_now - timedelta(days=max(1, int(body_retention_days)))).isoformat()
    audit_cutoff = (ref_now - timedelta(days=max(1, int(audit_retention_days)))).isoformat()

    if user_id is not None:
        c_body = await db.execute(
            """
            UPDATE mail_items
            SET body_text = '', raw_llm_json = NULL
            WHERE user_id = ? AND body_text != '' AND COALESCE(received_at, triaged_at) < ?
            """,
            (user_id, body_cutoff),
        )
        c_jobs = await db.execute(
            """
            DELETE FROM jobs
            WHERE user_id = ? AND status IN ('succeeded', 'failed', 'cancelled') AND created_at < ?
            """,
            (user_id, audit_cutoff),
        )
        c_audit = await db.execute(
            "DELETE FROM audit_log WHERE user_id = ? AND created_at < ?",
            (user_id, audit_cutoff),
        )
    else:
        c_body = await db.execute(
            """
            UPDATE mail_items
            SET body_text = '', raw_llm_json = NULL
            WHERE body_text != '' AND COALESCE(received_at, triaged_at) < ?
            """,
            (body_cutoff,),
        )
        c_jobs = await db.execute(
            """
            DELETE FROM jobs
            WHERE status IN ('succeeded', 'failed', 'cancelled') AND created_at < ?
            """,
            (audit_cutoff,),
        )
        c_audit = await db.execute(
            "DELETE FROM audit_log WHERE created_at < ?",
            (audit_cutoff,),
        )
    return {
        "bodies_trimmed": int(c_body.rowcount or 0),
        "jobs_pruned": int(c_jobs.rowcount or 0),
        "audit_pruned": int(c_audit.rowcount or 0),
    }
