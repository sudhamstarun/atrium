"""First-class resumable `mail.backfill_sweep` background job runner.

Follows strict safety & isolation invariants:
- Never reads or modifies `mail_accounts.cursor_json`.
- Never auto-drafts replies, never sends email, never permanently deletes.
- Skips messages newer than `max(15, mail_otp_expiry_minutes)` minutes so live
  `mail.autopilot` owns fresh mail and active OTP grace windows.
- Strictly separates IMAP fetch -> Ollama classify -> IMAP batch-file so the
  per-account IMAP semaphore is never held across LLM inference.
- Hardened in-memory bulk-sender cache (2-hit confirmation, sender_email only,
  `{"noise", "reading", "jobs"}` only, excludes personal webmail & high-stakes subjects,
  never persisted into `mail_rules`).
- Uses `INSERT OR IGNORE` on `mail_items` so concurrent autopilot runs never race.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from atrium.core.auth import ADMIN_USER_ID
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.scheduler import JobContext
from atrium.modules.mail.contacts import lookup_contact_signals
from atrium.modules.mail.filing import (
    apply_filing_batch_for_items,
    effective_filing_mode,
    parse_iso_datetime,
)
from atrium.modules.mail.providers.base import (
    RawMessage,
    extract_thread_root_id,
    is_noreply_sender,
    parse_sender_identity,
)
from atrium.modules.mail.rules import match_rule
from atrium.modules.mail.triage import (
    TRIAGE_SYSTEM_PROMPT,
    TriageResult,
    _build_triage_user_prompt,
    parse_triage_json,
    should_escalate_to_smart_model,
)

logger = logging.getLogger(__name__)

CACHEABLE_CATEGORIES: frozenset[str] = frozenset({"noise", "reading", "jobs"})
PERSONAL_WEBMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "yahoo.com",
        "proton.me",
        "protonmail.com",
        "fastmail.com",
    }
)
HIGH_STAKES_SUBJECT_RE = re.compile(
    r"\b(?:password|security|unrecognized|suspicious|fraud|locked|suspended|unauthorized|"
    r"verify|verification|2fa|otp|breach|dispute|chargeback|overdue|action required|"
    r"urgent|interview|offer)\b",
    re.IGNORECASE,
)


class SafeBulkSenderCache:
    """Per-run, per-account in-memory cache with 2-hit confirmation and strict safety guards."""

    def __init__(self) -> None:
        self._pending: dict[tuple[str, str], tuple[str, int]] = {}
        self._active: dict[tuple[str, str], TriageResult] = {}

    @staticmethod
    def is_eligible_sender(
        *,
        sender_email: str | None,
        sender_domain: str | None,
        is_bulk: bool,
        is_known_contact: bool,
        is_reply_to_me: bool,
    ) -> bool:
        addr = (sender_email or "").strip().lower()
        dom = (sender_domain or "").strip().lower().lstrip("@")
        if not addr or "@" not in addr:
            return False
        if dom in PERSONAL_WEBMAIL_DOMAINS:
            return False
        if is_known_contact or is_reply_to_me:
            return False
        return bool(is_bulk or is_noreply_sender(addr))

    @staticmethod
    def is_safe_subject(subject: str | None) -> bool:
        if not subject:
            return True
        return HIGH_STAKES_SUBJECT_RE.search(subject) is None

    def lookup(
        self,
        *,
        account_id: str,
        sender_email: str | None,
        sender_domain: str | None,
        subject: str | None,
        is_bulk: bool,
        has_attachments: bool,
        is_known_contact: bool,
        is_reply_to_me: bool,
    ) -> TriageResult | None:
        if has_attachments:
            return None
        if not self.is_eligible_sender(
            sender_email=sender_email,
            sender_domain=sender_domain,
            is_bulk=is_bulk,
            is_known_contact=is_known_contact,
            is_reply_to_me=is_reply_to_me,
        ):
            return None
        if not self.is_safe_subject(subject):
            return None
        key = (account_id, (sender_email or "").strip().lower())
        return self._active.get(key)

    def observe(
        self,
        *,
        account_id: str,
        sender_email: str | None,
        sender_domain: str | None,
        is_bulk: bool,
        is_known_contact: bool,
        is_reply_to_me: bool,
        result: TriageResult,
    ) -> bool:
        """Record an LLM classification; promotes to active cache on 2nd agreeing hit."""
        if not self.is_eligible_sender(
            sender_email=sender_email,
            sender_domain=sender_domain,
            is_bulk=is_bulk,
            is_known_contact=is_known_contact,
            is_reply_to_me=is_reply_to_me,
        ):
            return False
        if (
            result.category not in CACHEABLE_CATEGORIES
            or result.confidence < 0.90
            or result.urgency > 2
            or result.needs_reply
        ):
            return False

        key = (account_id, (sender_email or "").strip().lower())
        if key in self._active:
            return True
        prev = self._pending.get(key)
        if prev is not None and prev[0] == result.category:
            self._active[key] = TriageResult(
                category=result.category,
                confidence=result.confidence,
                urgency=min(2, result.urgency),
                needs_reply=False,
                summary=result.summary,
                action_hint=None,
            )
            self._pending.pop(key, None)
            return True
        self._pending[key] = (result.category, 1)
        return False

    @property
    def active_count(self) -> int:
        return len(self._active)


def _is_too_fresh(received_at: str | None, fresh_cutoff: datetime) -> bool:
    dt = parse_iso_datetime(received_at)
    if dt is None:
        return False
    return dt > fresh_cutoff


async def _classify_one(
    ctx: JobContext,
    *,
    account: dict[str, Any],
    msg: RawMessage,
    is_known_contact: bool,
    is_reply_to_me: bool,
    escalate_smart_model: bool,
) -> tuple[TriageResult, str, str]:
    sender_email = msg.sender_email
    if not sender_email:
        sender_email, _ = parse_sender_identity(msg.sender)
    prompt = _build_triage_user_prompt(
        sender=msg.sender,
        sender_email=sender_email,
        reply_to=msg.reply_to,
        to_addresses=msg.to_addresses,
        subject=msg.subject,
        received_at=msg.received_at,
        is_bulk=msg.is_bulk,
        body_text=msg.body_text[:600],
        account_email=account.get("email_address"),
        is_known_contact=is_known_contact,
        is_reply_to_me=is_reply_to_me,
        has_attachments=msg.has_attachments,
    )
    prompt_messages = [
        {"role": "system", "content": TRIAGE_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    completion = await ctx.complete_json(prompt_messages, num_predict=220)
    raw_json = completion.content or ""
    parsed = parse_triage_json(
        raw_json,
        msg.subject,
        min_confidence=ctx.settings.mail_min_confidence,
    )
    model_used = ctx.settings.fast_model

    if escalate_smart_model:
        smart_model = (ctx.settings.draft_model or "").strip() or (ctx.settings.model or "").strip()
        if (
            smart_model
            and smart_model != ctx.settings.fast_model
            and should_escalate_to_smart_model(
                parsed,
                is_known_contact=is_known_contact,
                is_reply_to_me=is_reply_to_me,
                is_bulk=msg.is_bulk,
                is_noreply=is_noreply_sender(sender_email),
                escalation_threshold=ctx.settings.mail_smart_escalation_confidence,
            )
        ):
            try:
                smart_comp = await ctx.complete_json(prompt_messages, model=smart_model, num_predict=240)
                smart_raw = smart_comp.content or ""
                smart_parsed = parse_triage_json(
                    smart_raw,
                    msg.subject,
                    min_confidence=ctx.settings.mail_min_confidence,
                )
                if smart_parsed.confidence > 0.0 or smart_raw.strip().startswith("{"):
                    parsed = smart_parsed
                    raw_json = smart_raw
                    model_used = f"{ctx.settings.fast_model}->{smart_model}"
            except Exception as exc:
                logger.warning("Backfill smart-model escalation failed (%s); keeping Tier-1 result.", exc)
    return parsed, model_used, raw_json


async def _handle_message(
    ctx: JobContext,
    *,
    account: dict[str, Any],
    msg: RawMessage,
    cache: SafeBulkSenderCache,
    use_bulk_cache: bool,
    escalate_smart_model: bool,
    filing_mode: str,
    stats: dict[str, int],
) -> dict[str, Any] | None:
    db: Database = ctx.db
    account_id = str(account["id"])
    owner_id = str(account.get("user_id") or ADMIN_USER_ID)

    existing = await db.fetchone(
        "SELECT * FROM mail_items WHERE account_id = ? AND external_id = ?",
        (account_id, msg.external_id),
    )
    if existing is not None:
        # Backfill uidvalidity on legacy skipped IMAP rows so they can be filed cleanly.
        if (
            account.get("provider") == "imap"
            and existing.get("uidvalidity") is None
            and msg.uidvalidity is not None
            and existing.get("filing_status") == "skipped"
        ):
            await db.execute(
                "UPDATE mail_items SET uidvalidity = ?, filing_status = 'pending', filing_error = NULL WHERE id = ?",
                (int(msg.uidvalidity), existing["id"]),
            )
            refreshed = await db.fetchone("SELECT * FROM mail_items WHERE id = ?", (existing["id"],))
            return refreshed
        if filing_mode == "shadow" or existing.get("filing_status") in ("filed", "labeled", "pending_expiry"):
            stats["skipped"] += 1
            return None
        return existing

    sender_email = msg.sender_email
    sender_domain = msg.sender_domain
    if not sender_email or not sender_domain:
        p_email, p_domain = parse_sender_identity(msg.sender)
        sender_email = sender_email or p_email
        sender_domain = sender_domain or p_domain

    is_known_contact, is_reply_to_me = await lookup_contact_signals(
        db,
        user_id=owner_id,
        account_id=account_id,
        sender_email=sender_email,
        in_reply_to=msg.in_reply_to,
        references=msg.references,
    )
    thread_root_id = msg.thread_root_id or extract_thread_root_id(
        msg.internet_msg_id, msg.in_reply_to, msg.references
    )

    matched_rule = await match_rule(
        db,
        user_id=owner_id,
        sender_email=sender_email,
        sender_domain=sender_domain,
        subject=msg.subject,
    )
    rule_id: str | None = None
    raw_llm_json: str | None = None

    if matched_rule is not None and matched_rule["category"] != "needs_attention":
        triage = TriageResult(
            category=matched_rule["category"],
            confidence=1.0,
            urgency=1,
            needs_reply=False,
            summary=msg.subject[:140],
            action_hint=None,
        )
        model_used = "rule"
        rule_id = matched_rule["id"]
        stats["rule_hits"] += 1
    else:
        cached_hit = (
            cache.lookup(
                account_id=account_id,
                sender_email=sender_email,
                sender_domain=sender_domain,
                subject=msg.subject,
                is_bulk=msg.is_bulk,
                has_attachments=msg.has_attachments,
                is_known_contact=is_known_contact,
                is_reply_to_me=is_reply_to_me,
            )
            if (use_bulk_cache and matched_rule is None)
            else None
        )
        if cached_hit is not None:
            triage = TriageResult(
                category=cached_hit.category,
                confidence=cached_hit.confidence,
                urgency=cached_hit.urgency,
                needs_reply=False,
                summary=msg.subject[:140],
                action_hint=None,
            )
            model_used = "backfill_cache"
            stats["cache_hits"] += 1
        else:
            triage, model_used, raw_llm_json = await _classify_one(
                ctx,
                account=account,
                msg=msg,
                is_known_contact=is_known_contact,
                is_reply_to_me=is_reply_to_me,
                escalate_smart_model=escalate_smart_model,
            )
            if matched_rule is not None:
                rule_id = matched_rule["id"]
                stats["rule_hits"] += 1
                triage = TriageResult(
                    category="needs_attention",
                    confidence=1.0,
                    urgency=max(3, triage.urgency),
                    needs_reply=triage.needs_reply,
                    summary=triage.summary or msg.subject[:140],
                    action_hint=triage.action_hint,
                )
                model_used = f"rule+{model_used}"
            elif use_bulk_cache:
                cache.observe(
                    account_id=account_id,
                    sender_email=sender_email,
                    sender_domain=sender_domain,
                    is_bulk=msg.is_bulk,
                    is_known_contact=is_known_contact,
                    is_reply_to_me=is_reply_to_me,
                    result=triage,
                )

    # Avoid bloating SQLite with old body text already past retention window.
    body_cutoff = datetime.now(timezone.utc) - timedelta(days=ctx.settings.mail_body_retention_days)
    rec_dt = parse_iso_datetime(msg.received_at)
    stored_body = "" if (rec_dt is not None and rec_dt < body_cutoff) else msg.body_text

    item_id = new_id()
    now = utc_now_iso()
    attachments_json = json.dumps(msg.attachments) if msg.attachments else None
    cur = await db.execute(
        """
        INSERT OR IGNORE INTO mail_items (
            id, user_id, account_id, external_id, internet_msg_id, thread_root_id,
            sender, sender_email, sender_domain, reply_to, to_addresses, cc_addresses,
            web_link, has_attachments, attachments_json, is_bulk, unsubscribe_url,
            subject, received_at, snippet, body_text, category, confidence, urgency,
            summary, action_hint, dismissed, rule_id, filing_status, uidvalidity,
            model_used, raw_llm_json, triaged_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'pending', ?, ?, ?, ?)
        """,
        (
            item_id,
            owner_id,
            account_id,
            msg.external_id,
            msg.internet_msg_id,
            thread_root_id,
            msg.sender,
            sender_email,
            sender_domain,
            msg.reply_to,
            msg.to_addresses,
            msg.cc_addresses,
            msg.web_link,
            1 if msg.has_attachments else 0,
            attachments_json,
            1 if msg.is_bulk else 0,
            msg.unsubscribe_url,
            msg.subject,
            msg.received_at,
            msg.snippet,
            stored_body,
            triage.category,
            triage.confidence,
            triage.urgency,
            triage.summary,
            triage.action_hint,
            rule_id,
            int(msg.uidvalidity) if msg.uidvalidity is not None else None,
            model_used,
            raw_llm_json,
            now,
        ),
    )
    if (cur.rowcount or 0) != 1:
        # Concurrent autopilot run inserted this message first; skip double-filing.
        stats["skipped"] += 1
        return None
    stats["inserted"] += 1
    return await db.fetchone("SELECT * FROM mail_items WHERE id = ?", (item_id,))


def _tally_outcomes(outcomes: list[dict[str, Any]], stats: dict[str, int]) -> None:
    for o in outcomes:
        st = o.get("status")
        if st == "filed":
            stats["filed"] += 1
        elif st in ("labeled", "pending_expiry"):
            stats["labeled"] += 1
        elif st == "error":
            stats["errors"] += 1


async def run_backfill_sweep(
    ctx: JobContext,
    *,
    accounts: list[dict[str, Any]],
    provider_factory: Any,
    secret_store: Any,
) -> dict[str, Any]:
    """Execute a resumable, progress-reporting historical INBOX sweep inside the Scheduler."""
    payload = ctx.payload or {}
    lookback_days = max(1, min(int(payload.get("lookback_days") or 180), 730))
    batch_size = max(5, min(int(payload.get("batch_size") or 25), 100))
    max_messages = max(0, int(payload.get("max_messages") or 0))
    use_bulk_cache = bool(payload.get("use_bulk_cache", True))
    escalate_smart_model = bool(payload.get("escalate_smart_model", False))

    now_utc = datetime.now(timezone.utc)
    cutoff_dt = now_utc - timedelta(days=lookback_days)
    fresh_minutes = max(15, int(ctx.settings.mail_otp_expiry_minutes))
    fresh_cutoff = now_utc - timedelta(minutes=fresh_minutes)

    cache = SafeBulkSenderCache()
    t0 = time.monotonic()
    last_report = 0.0

    progress: dict[str, Any] = {
        "lookback_days": lookback_days,
        "batch_size": batch_size,
        "use_bulk_cache": use_bulk_cache,
        "escalate_smart_model": escalate_smart_model,
        "current_account": None,
        "total": 0,
        "processed": 0,
        "inserted": 0,
        "skipped": 0,
        "filed": 0,
        "labeled": 0,
        "rule_hits": 0,
        "cache_hits": 0,
        "errors": 0,
        "active_cache_senders": 0,
        "rate_per_sec": 0.0,
        "accounts": [],
    }

    async def _flush_progress(*, force: bool = False) -> None:
        nonlocal last_report
        elapsed = max(0.001, time.monotonic() - t0)
        progress["active_cache_senders"] = cache.active_count
        progress["rate_per_sec"] = round(progress["processed"] / elapsed, 2)
        if force or (time.monotonic() - last_report) >= 1.5:
            last_report = time.monotonic()
            await ctx.report_progress(progress)

    await _flush_progress(force=True)

    for account in accounts:
        acct_label = str(account["label"])
        filing_mode = effective_filing_mode(account, ctx.settings)
        provider = provider_factory(account, secret_store, ctx.settings)
        acct_stats: dict[str, int] = {
            "total": 0,
            "processed": 0,
            "inserted": 0,
            "skipped": 0,
            "filed": 0,
            "labeled": 0,
            "rule_hits": 0,
            "cache_hits": 0,
            "errors": 0,
        }
        acct_summary: dict[str, Any] = {"label": acct_label, "provider": account["provider"], "stats": acct_stats}
        progress["current_account"] = acct_label
        progress["accounts"].append(acct_summary)
        await _flush_progress(force=True)

        remaining_cap = max_messages if max_messages > 0 else None

        try:
            if account["provider"] == "imap":
                list_fn = getattr(provider, "list_inbox_uids_since", None)
                fetch_fn = getattr(provider, "fetch_inbox_messages_by_uids", None)
                if list_fn is None or fetch_fn is None:
                    acct_summary["error"] = "IMAP provider missing backfill helpers."
                    continue
                uids: list[str] = await list_fn(since=cutoff_dt)
                if remaining_cap is not None:
                    uids = uids[:remaining_cap]
                acct_stats["total"] = len(uids)
                progress["total"] += len(uids)
                await _flush_progress(force=True)

                for i in range(0, len(uids), batch_size):
                    chunk = uids[i : i + batch_size]
                    msgs: list[RawMessage] = await fetch_fn(
                        uids=chunk,
                        max_body_chars=ctx.settings.mail_max_body_chars,
                    )
                    pending_items: list[dict[str, Any]] = []
                    for msg in msgs:
                        if _is_too_fresh(msg.received_at, fresh_cutoff):
                            acct_stats["skipped"] += 1
                            acct_stats["processed"] += 1
                            progress["skipped"] += 1
                            progress["processed"] += 1
                            continue
                        prev_counts = {k: acct_stats[k] for k in ("inserted", "skipped", "rule_hits", "cache_hits")}
                        item = await _handle_message(
                            ctx,
                            account=account,
                            msg=msg,
                            cache=cache,
                            use_bulk_cache=use_bulk_cache,
                            escalate_smart_model=escalate_smart_model,
                            filing_mode=filing_mode,
                            stats=acct_stats,
                        )
                        for k, before in prev_counts.items():
                            progress[k] += acct_stats[k] - before
                        acct_stats["processed"] += 1
                        progress["processed"] += 1
                        if item is not None:
                            pending_items.append(item)
                    if pending_items:
                        outcomes = await apply_filing_batch_for_items(
                            ctx.db,
                            account=account,
                            provider=provider,
                            items=pending_items,
                            settings=ctx.settings,
                            actor="backfill_sweep",
                        )
                        prev_fl = {k: acct_stats[k] for k in ("filed", "labeled", "errors")}
                        _tally_outcomes(outcomes, acct_stats)
                        for k, before in prev_fl.items():
                            progress[k] += acct_stats[k] - before
                    await _flush_progress(force=True)

            elif account["provider"] == "ms_graph":
                list_ids_fn = getattr(provider, "list_inbox_ids_since", None)
                fetch_ids_fn = getattr(provider, "fetch_inbox_messages_by_ids", None)
                if list_ids_fn is not None and fetch_ids_fn is not None:
                    msg_ids: list[str] = await list_ids_fn(since=cutoff_dt)
                    if remaining_cap is not None:
                        msg_ids = msg_ids[:remaining_cap]
                    acct_stats["total"] = len(msg_ids)
                    progress["total"] += len(msg_ids)
                    await _flush_progress(force=True)

                    for i in range(0, len(msg_ids), batch_size):
                        chunk = msg_ids[i : i + batch_size]
                        msgs = await fetch_ids_fn(
                            ids=chunk,
                            max_body_chars=ctx.settings.mail_max_body_chars,
                        )
                        pending_items = []
                        for msg in msgs:
                            if _is_too_fresh(msg.received_at, fresh_cutoff):
                                acct_stats["skipped"] += 1
                                acct_stats["processed"] += 1
                                progress["skipped"] += 1
                                progress["processed"] += 1
                                continue
                            prev_counts = {k: acct_stats[k] for k in ("inserted", "skipped", "rule_hits", "cache_hits")}
                            item = await _handle_message(
                                ctx,
                                account=account,
                                msg=msg,
                                cache=cache,
                                use_bulk_cache=use_bulk_cache,
                                escalate_smart_model=escalate_smart_model,
                                filing_mode=filing_mode,
                                stats=acct_stats,
                            )
                            for k, before in prev_counts.items():
                                progress[k] += acct_stats[k] - before
                            acct_stats["processed"] += 1
                            progress["processed"] += 1
                            if item is not None:
                                pending_items.append(item)
                        if pending_items:
                            outcomes = await apply_filing_batch_for_items(
                                ctx.db,
                                account=account,
                                provider=provider,
                                items=pending_items,
                                settings=ctx.settings,
                                actor="backfill_sweep",
                            )
                            prev_fl = {k: acct_stats[k] for k in ("filed", "labeled", "errors")}
                            _tally_outcomes(outcomes, acct_stats)
                            for k, before in prev_fl.items():
                                progress[k] += acct_stats[k] - before
                        await _flush_progress(force=True)
                    continue

                page_fn = getattr(provider, "list_inbox_page_since", None)
                if page_fn is None:
                    acct_summary["error"] = "Graph provider missing backfill helper."
                    continue
                next_url: str | None = None
                est_total: int | None = None
                fetched_so_far = 0
                while True:
                    page_limit = batch_size
                    if remaining_cap is not None:
                        left = remaining_cap - fetched_so_far
                        if left <= 0:
                            break
                        page_limit = min(page_limit, left)
                    msgs, next_url, page_total = await page_fn(
                        since=cutoff_dt,
                        page_size=page_limit,
                        max_body_chars=ctx.settings.mail_max_body_chars,
                        next_url=next_url,
                    )
                    if est_total is None and page_total is not None:
                        est_total = min(page_total, remaining_cap) if remaining_cap is not None else page_total
                        acct_stats["total"] = est_total
                        progress["total"] += est_total
                        await _flush_progress(force=True)
                    if not msgs:
                        break
                    fetched_so_far += len(msgs)
                    pending_items = []
                    for msg in msgs:
                        if _is_too_fresh(msg.received_at, fresh_cutoff):
                            acct_stats["skipped"] += 1
                            acct_stats["processed"] += 1
                            progress["skipped"] += 1
                            progress["processed"] += 1
                            continue
                        prev_counts = {k: acct_stats[k] for k in ("inserted", "skipped", "rule_hits", "cache_hits")}
                        item = await _handle_message(
                            ctx,
                            account=account,
                            msg=msg,
                            cache=cache,
                            use_bulk_cache=use_bulk_cache,
                            escalate_smart_model=escalate_smart_model,
                            filing_mode=filing_mode,
                            stats=acct_stats,
                        )
                        for k, before in prev_counts.items():
                            progress[k] += acct_stats[k] - before
                        acct_stats["processed"] += 1
                        progress["processed"] += 1
                        if item is not None:
                            pending_items.append(item)
                    if pending_items:
                        outcomes = await apply_filing_batch_for_items(
                            ctx.db,
                            account=account,
                            provider=provider,
                            items=pending_items,
                            settings=ctx.settings,
                            actor="backfill_sweep",
                        )
                        prev_fl = {k: acct_stats[k] for k in ("filed", "labeled", "errors")}
                        _tally_outcomes(outcomes, acct_stats)
                        for k, before in prev_fl.items():
                            progress[k] += acct_stats[k] - before
                    await _flush_progress(force=True)
                    if not next_url:
                        break
            else:
                acct_summary["error"] = f"Unsupported provider {account['provider']!r}."
        except asyncio.CancelledError:
            await _flush_progress(force=True)
            raise
        except Exception as exc:
            logger.exception("Backfill sweep failed for account %s", acct_label)
            acct_summary["error"] = str(exc)[:300]
            acct_stats["errors"] += 1
            progress["errors"] += 1
            await _flush_progress(force=True)

    progress["current_account"] = None
    await _flush_progress(force=True)
    return progress
