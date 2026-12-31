"""Sent-mail contact graph & Message-ID memory for Tier-0 / Tier-2 triage signals."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from atrium.core.auth import ADMIN_USER_ID
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.modules.mail.providers.base import SentContactEntry, normalize_msgid

logger = logging.getLogger(__name__)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def should_sync_contacts(account: dict[str, Any], *, sync_interval_hours: float = 24.0, now: datetime | None = None) -> bool:
    last_raw = account.get("contacts_synced_at")
    if not last_raw:
        return True
    last_dt = _parse_iso(str(last_raw))
    if last_dt is None:
        return True
    ref_now = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    return last_dt <= (ref_now - timedelta(hours=sync_interval_hours))


async def sync_sent_contacts_for_account(
    db: Database,
    *,
    account: dict[str, Any],
    provider: Any,
    limit: int = 200,
    force: bool = False,
    sync_interval_hours: float = 24.0,
) -> dict[str, int]:
    """Index recipients and Message-IDs from the account's Sent folder into SQLite."""
    fetch_fn = getattr(provider, "fetch_sent_contacts", None)
    if fetch_fn is None:
        return {"contacts_upserted": 0, "msgids_upserted": 0}
    if not force and not should_sync_contacts(account, sync_interval_hours=sync_interval_hours):
        return {"contacts_upserted": 0, "msgids_upserted": 0}

    owner_id = str(account.get("user_id") or ADMIN_USER_ID)
    account_id = str(account["id"])
    now = utc_now_iso()

    try:
        entries: list[SentContactEntry] = await fetch_fn(limit=limit)
    except Exception as exc:
        logger.warning("Sent contact sync failed for %s: %s", account.get("label"), exc)
        return {"contacts_upserted": 0, "msgids_upserted": 0}

    # Aggregate contacts per email address in this batch
    contact_counts: dict[str, tuple[str | None, int, str]] = {}
    msgids: dict[str, str] = {}
    for entry in entries:
        sent_at = entry.sent_at or now
        imsg = normalize_msgid(entry.internet_msg_id)
        if imsg and imsg not in msgids:
            msgids[imsg] = sent_at
        addr = (entry.email or "").strip().lower()
        if addr and "@" in addr:
            prev = contact_counts.get(addr)
            if prev is None:
                contact_counts[addr] = (entry.display_name, 1, sent_at)
            else:
                disp = prev[0] or entry.display_name
                latest = sent_at if sent_at > prev[2] else prev[2]
                contact_counts[addr] = (disp, prev[1] + 1, latest)

    contacts_upserted = 0
    for addr, (disp, count, last_sent_at) in contact_counts.items():
        await db.execute(
            """
            INSERT INTO mail_contacts (id, user_id, account_id, email, display_name, sent_count, last_sent_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, account_id, email) DO UPDATE SET
                display_name = COALESCE(excluded.display_name, mail_contacts.display_name),
                sent_count = MAX(mail_contacts.sent_count, excluded.sent_count),
                last_sent_at = MAX(mail_contacts.last_sent_at, excluded.last_sent_at)
            """,
            (new_id(), owner_id, account_id, addr, disp, count, last_sent_at),
        )
        contacts_upserted += 1

    msgids_upserted = 0
    for imsg, sent_at in msgids.items():
        await db.execute(
            """
            INSERT INTO mail_sent_msgids (user_id, account_id, internet_msg_id, sent_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(account_id, internet_msg_id) DO NOTHING
            """,
            (owner_id, account_id, imsg, sent_at),
        )
        msgids_upserted += 1

    await db.execute(
        "UPDATE mail_accounts SET contacts_synced_at = ? WHERE id = ?",
        (now, account_id),
    )
    account["contacts_synced_at"] = now
    return {"contacts_upserted": contacts_upserted, "msgids_upserted": msgids_upserted}


async def lookup_contact_signals(
    db: Database,
    *,
    user_id: str,
    account_id: str,
    sender_email: str | None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> tuple[bool, bool]:
    """Return `(is_known_contact, is_reply_to_me)` strictly scoped to `user_id`."""
    is_known = False
    clean_sender = (sender_email or "").strip().lower()
    if clean_sender:
        row = await db.fetchone(
            "SELECT id FROM mail_contacts WHERE user_id = ? AND account_id = ? AND email = ?",
            (user_id, account_id, clean_sender),
        )
        is_known = row is not None

    is_reply_to_me = False
    candidate_ids: list[str] = []
    norm_irt = normalize_msgid(in_reply_to)
    if norm_irt:
        candidate_ids.append(norm_irt)
    if references:
        tokens = re.findall(r"<[^>]+>", references) or references.split()
        for tok in tokens:
            norm = normalize_msgid(tok)
            if norm and norm not in candidate_ids:
                candidate_ids.append(norm)
    if candidate_ids:
        placeholders = ", ".join("?" for _ in candidate_ids)
        row = await db.fetchone(
            f"""
            SELECT internet_msg_id FROM mail_sent_msgids
            WHERE user_id = ? AND account_id = ? AND internet_msg_id IN ({placeholders})
            LIMIT 1
            """,
            (user_id, account_id, *candidate_ids),
        )
        is_reply_to_me = row is not None

    return is_known, is_reply_to_me
