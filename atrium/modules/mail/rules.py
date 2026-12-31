"""Deterministic pre-LLM mail rules engine and noisy-sender leaderboard."""

from __future__ import annotations

from typing import Any, Literal

from atrium.core.auth import ADMIN_USER_ID
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.modules.mail.providers.base import extract_https_unsubscribe

RuleMatchType = Literal["sender_email", "sender_domain", "subject_contains"]
RuleCategory = Literal[
    "needs_attention",
    "security_otp",
    "finance",
    "deliveries",
    "jobs",
    "reading",
    "noise",
    "paper_trail",
]

_MATCH_PRIORITY: dict[str, int] = {
    "sender_email": 0,
    "sender_domain": 1,
    "subject_contains": 2,
}


def normalize_pattern(match_type: RuleMatchType, pattern: str) -> str:
    """Normalize a rule pattern for consistent deduplication and matching."""
    cleaned = (pattern or "").strip().lower()
    if match_type == "sender_domain":
        cleaned = cleaned.lstrip("@")
    if not cleaned:
        raise ValueError("Rule pattern must not be empty.")
    return cleaned


def _public_rule(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["enabled"] = bool(out.get("enabled"))
    out["hit_count"] = int(out.get("hit_count") or 0)
    return out


async def list_rules(db: Database, *, user_id: str = ADMIN_USER_ID) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT id, user_id, match_type, pattern, category, source, enabled, hit_count, created_at
        FROM mail_rules
        WHERE user_id = ?
        ORDER BY
            CASE match_type
                WHEN 'sender_email' THEN 0
                WHEN 'sender_domain' THEN 1
                ELSE 2
            END,
            hit_count DESC,
            created_at DESC
        """,
        (user_id,),
    )
    return [_public_rule(row) for row in rows]


async def upsert_rule(
    db: Database,
    *,
    match_type: RuleMatchType,
    pattern: str,
    category: RuleCategory,
    source: str = "manual",
    enabled: bool = True,
    user_id: str = ADMIN_USER_ID,
) -> dict[str, Any]:
    """Create or update a deterministic mail rule keyed on `(user_id, match_type, pattern)`."""
    norm = normalize_pattern(match_type, pattern)
    existing = await db.fetchone(
        "SELECT id FROM mail_rules WHERE user_id = ? AND match_type = ? AND pattern = ?",
        (user_id, match_type, norm),
    )
    if existing is not None:
        await db.execute(
            """
            UPDATE mail_rules
            SET category = ?, source = ?, enabled = ?
            WHERE id = ? AND user_id = ?
            """,
            (category, source, 1 if enabled else 0, existing["id"], user_id),
        )
        row = await db.fetchone(
            "SELECT * FROM mail_rules WHERE id = ? AND user_id = ?",
            (existing["id"], user_id),
        )
    else:
        rule_id = new_id()
        await db.execute(
            """
            INSERT INTO mail_rules (id, user_id, match_type, pattern, category, source, enabled, hit_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (rule_id, user_id, match_type, norm, category, source, 1 if enabled else 0, utc_now_iso()),
        )
        row = await db.fetchone(
            "SELECT * FROM mail_rules WHERE id = ? AND user_id = ?",
            (rule_id, user_id),
        )
    assert row is not None
    return _public_rule(row)


async def update_rule(
    db: Database,
    rule_id: str,
    *,
    user_id: str = ADMIN_USER_ID,
    category: RuleCategory | None = None,
    enabled: bool | None = None,
    match_type: RuleMatchType | None = None,
    pattern: str | None = None,
) -> dict[str, Any] | None:
    """Update an existing mail rule's category, enabled state, match_type, or pattern."""
    existing = await db.fetchone(
        "SELECT * FROM mail_rules WHERE id = ? AND user_id = ?",
        (rule_id, user_id),
    )
    if existing is None:
        return None
    next_type: RuleMatchType = match_type or existing["match_type"]
    next_pattern = normalize_pattern(next_type, pattern) if pattern is not None else existing["pattern"]
    next_category = category or existing["category"]
    next_enabled = (1 if enabled else 0) if enabled is not None else int(existing["enabled"])

    if (next_type, next_pattern) != (existing["match_type"], existing["pattern"]):
        dup = await db.fetchone(
            "SELECT id FROM mail_rules WHERE user_id = ? AND match_type = ? AND pattern = ? AND id != ?",
            (user_id, next_type, next_pattern, rule_id),
        )
        if dup is not None:
            raise ValueError(f"A rule for {next_type}={next_pattern!r} already exists.")

    await db.execute(
        """
        UPDATE mail_rules
        SET match_type = ?, pattern = ?, category = ?, enabled = ?
        WHERE id = ? AND user_id = ?
        """,
        (next_type, next_pattern, next_category, next_enabled, rule_id, user_id),
    )
    row = await db.fetchone(
        "SELECT * FROM mail_rules WHERE id = ? AND user_id = ?",
        (rule_id, user_id),
    )
    return _public_rule(row) if row is not None else None


async def apply_rule_retroactively(
    db: Database,
    rule: dict[str, Any],
    *,
    user_id: str = ADMIN_USER_ID,
) -> list[str]:
    """Recategorize existing undismissed `mail_items` matching `rule` and mark them pending filing."""
    if not rule.get("enabled", True):
        return []
    mtype = str(rule.get("match_type") or "")
    pat = str(rule.get("pattern") or "").strip().lower()
    category = str(rule.get("category") or "")
    if not pat or not category:
        return []

    rows = await db.fetchall(
        """
        SELECT id, sender_email, sender_domain, subject, category, filing_status
        FROM mail_items
        WHERE user_id = ? AND dismissed = 0 AND category != ?
        """,
        (user_id, category),
    )
    matched_ids: list[str] = []
    for row in rows:
        email_norm = (row.get("sender_email") or "").strip().lower()
        domain_norm = (row.get("sender_domain") or "").strip().lower().lstrip("@")
        subj_norm = (row.get("subject") or "").lower()
        is_hit = False
        if mtype == "sender_email" and email_norm == pat:
            is_hit = True
        elif mtype == "sender_domain" and domain_norm and (
            domain_norm == pat or domain_norm.endswith("." + pat)
        ):
            is_hit = True
        elif mtype == "subject_contains" and pat in subj_norm:
            is_hit = True
        if is_hit:
            matched_ids.append(str(row["id"]))

    if not matched_ids:
        return []

    placeholders = ", ".join("?" for _ in matched_ids)
    await db.execute(
        f"""
        UPDATE mail_items
        SET category = ?, rule_id = ?, confidence = 1.0,
            filing_status = CASE WHEN filing_status = 'skipped' THEN 'skipped' ELSE 'pending' END
        WHERE user_id = ? AND id IN ({placeholders})
        """,
        (category, rule["id"], user_id, *matched_ids),
    )
    return matched_ids


async def delete_rule(db: Database, rule_id: str, *, user_id: str = ADMIN_USER_ID) -> bool:
    cursor = await db.execute(
        "DELETE FROM mail_rules WHERE id = ? AND user_id = ?",
        (rule_id, user_id),
    )
    return (cursor.rowcount or 0) > 0


async def match_rule(
    db: Database,
    *,
    sender_email: str | None,
    sender_domain: str | None,
    subject: str,
    user_id: str = ADMIN_USER_ID,
) -> dict[str, Any] | None:
    """Match an incoming message against enabled rules for `user_id` before invoking the LLM.

    Strict precedence: `sender_email` > `sender_domain` > `subject_contains`.
    Increments `hit_count` when a rule matches.
    """
    rows = await db.fetchall(
        "SELECT * FROM mail_rules WHERE user_id = ? AND enabled = 1",
        (user_id,),
    )
    if not rows:
        return None

    email_norm = (sender_email or "").strip().lower()
    domain_norm = (sender_domain or "").strip().lower().lstrip("@")
    subject_norm = (subject or "").lower()

    ordered = sorted(
        rows,
        key=lambda r: (
            _MATCH_PRIORITY.get(str(r.get("match_type") or ""), 99),
            -len(str(r.get("pattern") or "")),
            str(r.get("created_at") or ""),
        ),
    )

    matched: dict[str, Any] | None = None
    for rule in ordered:
        mtype = rule["match_type"]
        pat = str(rule["pattern"] or "").lower()
        if not pat:
            continue
        if mtype == "sender_email" and email_norm and email_norm == pat:
            matched = rule
            break
        if mtype == "sender_domain" and domain_norm and (
            domain_norm == pat or domain_norm.endswith("." + pat)
        ):
            matched = rule
            break
        if mtype == "subject_contains" and pat in subject_norm:
            matched = rule
            break

    if matched is None:
        return None

    await db.execute(
        "UPDATE mail_rules SET hit_count = hit_count + 1 WHERE id = ?",
        (matched["id"],),
    )
    updated = await db.fetchone("SELECT * FROM mail_rules WHERE id = ?", (matched["id"],))
    return _public_rule(updated or matched)


async def list_noisy_senders(
    db: Database,
    *,
    category: str | None = "noise",
    limit: int = 30,
    user_id: str = ADMIN_USER_ID,
) -> list[dict[str, Any]]:
    """Aggregate frequent senders for `user_id` with safe `https://` unsubscribe URLs."""
    clauses: list[str] = ["user_id = ?"]
    params: list[Any] = [user_id]
    if category:
        clauses.append("category = ?")
        params.append(category)
    where = f"WHERE {' AND '.join(clauses)}"
    params.append(limit)

    rows = await db.fetchall(
        f"""
        SELECT
            COALESCE(NULLIF(sender_email, ''), lower(sender)) AS sender_key,
            MAX(sender_email) AS sender_email,
            MAX(sender_domain) AS sender_domain,
            MAX(sender) AS sample_sender,
            MAX(category) AS primary_category,
            COUNT(*) AS count,
            MAX(CASE WHEN unsubscribe_url LIKE 'https://%' THEN unsubscribe_url ELSE NULL END) AS unsubscribe_url,
            MAX(COALESCE(received_at, triaged_at)) AS last_seen_at
        FROM mail_items
        {where}
        GROUP BY sender_key
        ORDER BY count DESC, last_seen_at DESC
        LIMIT ?
        """,
        tuple(params),
    )

    rules = await db.fetchall(
        "SELECT id, match_type, pattern, category FROM mail_rules WHERE user_id = ? AND enabled = 1",
        (user_id,),
    )
    email_rules: dict[str, dict[str, Any]] = {}
    domain_rules: dict[str, dict[str, Any]] = {}
    for rule in rules:
        pat = str(rule["pattern"] or "").lower()
        if rule["match_type"] == "sender_email":
            email_rules[pat] = rule
        elif rule["match_type"] == "sender_domain":
            domain_rules[pat] = rule

    out: list[dict[str, Any]] = []
    for row in rows:
        s_email = (row.get("sender_email") or "").strip().lower() or None
        s_domain = (row.get("sender_domain") or "").strip().lower() or None
        matched_rule = email_rules.get(s_email or "") if s_email else None
        if matched_rule is None and s_domain:
            matched_rule = domain_rules.get(s_domain)
            if matched_rule is None:
                for pat, d_rule in sorted(domain_rules.items(), key=lambda kv: -len(kv[0])):
                    if s_domain.endswith("." + pat):
                        matched_rule = d_rule
                        break
        safe_unsub = extract_https_unsubscribe(row.get("unsubscribe_url"))
        out.append(
            {
                "sender_email": s_email or row["sender_key"],
                "sender_domain": s_domain,
                "sample_sender": row.get("sample_sender") or row["sender_key"],
                "primary_category": row.get("primary_category") or (category or "noise"),
                "count": int(row.get("count") or 0),
                "unsubscribe_url": safe_unsub,
                "last_seen_at": row.get("last_seen_at"),
                "has_rule": matched_rule is not None,
                "rule_id": matched_rule["id"] if matched_rule else None,
                "rule_category": matched_rule["category"] if matched_rule else None,
            }
        )
    return out
