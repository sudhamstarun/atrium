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
from atrium.modules.mail.providers.base import FilingAction, FilingResult

logger = logging.getLogger(__name__)

BUCKET_SUFFIXES: dict[str, str] = {
    "needs_attention": "Attention",
    "security_otp": "Security",
    "paper_trail": "Paper Trail",
    "reading": "Reading",
    "noise": "Noise",
}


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
    label = f"{prefix}/{suffix}"
    folder_name = f"{prefix} - {suffix}"

    if filing_mode == "shadow":
        return FilingAction(
            label=label,
            folder_name=folder_name,
            archive_from_inbox=False,
            mark_read=False,
            next_status="shadow",
            apply_external=False,
        )

    if filing_mode == "label_only":
        return FilingAction(
            label=label,
            folder_name=folder_name,
            archive_from_inbox=False,
            mark_read=False,
            next_status="labeled",
            apply_external=True,
        )

    # auto_file mode
    if effective_category == "needs_attention":
        return FilingAction(
            label=label,
            folder_name=folder_name,
            archive_from_inbox=False,
            mark_read=False,
            next_status="labeled",
            apply_external=True,
        )

    if effective_category == "security_otp":
        ref_now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        rec_dt = parse_iso_datetime(received_at)
        expired = rec_dt is not None and rec_dt <= (ref_now - timedelta(minutes=otp_expiry_minutes))
        if expired:
            return FilingAction(
                label=label,
                folder_name=folder_name,
                archive_from_inbox=True,
                mark_read=True,
                next_status="filed",
                apply_external=True,
            )
        return FilingAction(
            label=label,
            folder_name=folder_name,
            archive_from_inbox=False,
            mark_read=False,
            next_status="pending_expiry",
            apply_external=True,
        )

    if effective_category == "noise":
        return FilingAction(
            label=label,
            folder_name=folder_name,
            archive_from_inbox=True,
            mark_read=True,
            next_status="filed",
            apply_external=True,
        )

    # paper_trail & reading
    return FilingAction(
        label=label,
        folder_name=folder_name,
        archive_from_inbox=True,
        mark_read=False,
        next_status="filed",
        apply_external=True,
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


async def _persist_folder_ids(db: Database, account: dict[str, Any], folder_ids: dict[str, str]) -> None:
    cfg = _load_account_config(account)
    existing = cfg.get("folder_ids")
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged.update(folder_ids)
    cfg["folder_ids"] = merged
    encoded = json.dumps(cfg)
    await db.execute(
        "UPDATE mail_accounts SET config_json = ? WHERE id = ?",
        (encoded, account["id"]),
    )
    account["config_json"] = encoded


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
    action = plan_filing_action(
        category=str(item.get("category") or "needs_attention"),
        confidence=float(item.get("confidence") if item.get("confidence") is not None else 0.0),
        received_at=item.get("received_at") or item.get("triaged_at"),
        filing_mode=settings.mail_filing_mode,
        min_confidence=settings.mail_min_confidence,
        otp_expiry_minutes=settings.mail_otp_expiry_minutes,
        label_prefix=settings.mail_label_prefix,
        now=now,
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
        result: FilingResult | None = await apply_fn(
            external_id=str(item["external_id"]),
            action=action,
            expected_uidvalidity=int(uidvalidity) if uidvalidity is not None else None,
            folder_ids=folder_ids,
        )
        if result and result.folder_ids:
            await _persist_folder_ids(db, account, result.folder_ids)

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
                SET external_id = ?, filing_status = ?, filed_at = COALESCE(?, filed_at), filing_error = NULL
                WHERE id = ?
                """,
                (new_external_id, final_status, filed_at, item["id"]),
            )
        else:
            await db.execute(
                """
                UPDATE mail_items
                SET filing_status = ?, filed_at = COALESCE(?, filed_at), filing_error = NULL
                WHERE id = ?
                """,
                (final_status, filed_at, item["id"]),
            )
        audit_action = "mail.filed" if action.archive_from_inbox else "mail.labeled"
        audit_detail: dict[str, Any] = {
            "account_id": account["id"],
            "account_label": account["label"],
            "mode": settings.mail_filing_mode,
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
                "mode": settings.mail_filing_mode,
                "error": err_msg,
            },
        )
        return {"item_id": item["id"], "status": "error", "error": err_msg}


async def sweep_expired_otp_items(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    settings: Settings,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Archive `security_otp` emails whose grace window has elapsed (auto_file mode only)."""
    if settings.mail_filing_mode != "auto_file":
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

    outcomes: list[dict[str, Any]] = []
    for row in rows:
        rec_dt = parse_iso_datetime(row.get("received_at") or row.get("triaged_at"))
        if rec_dt is None or rec_dt > cutoff:
            continue
        outcome = await apply_filing_for_item(
            db,
            account=account,
            provider=provider,
            item=row,
            settings=settings,
            now=ref_now,
        )
        outcomes.append(outcome)
    return outcomes
