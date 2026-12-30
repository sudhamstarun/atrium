"""Deterministic pre-LLM mail rules engine and noisy-sender leaderboard."""

from __future__ import annotations

from typing import Any, Literal

from atrium.core.db import Database, new_id, utc_now_iso
from atrium.modules.mail.providers.base import extract_https_unsubscribe

RuleMatchType = Literal["sender_email", "sender_domain", "subject_contains"]
RuleCategory = Literal["needs_attention", "security_otp", "paper_trail", "reading", "noise"]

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


async def list_rules(db: Database) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT id, match_type, pattern, category, source, enabled, hit_count, created_at
        FROM mail_rules
        ORDER BY
            CASE match_type
                WHEN 'sender_email' THEN 0
                WHEN 'sender_domain' THEN 1
                ELSE 2
            END,
            hit_count DESC,
            created_at DESC
        """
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
) -> dict[str, Any]:
    """Create or update a deterministic mail rule keyed on `(match_type, pattern)`."""
    norm = normalize_pattern(match_type, pattern)
    existing = await db.fetchone(
        "SELECT id FROM mail_rules WHERE match_type = ? AND pattern = ?",
        (match_type, norm),
    )
    if existing is not None:
        await db.execute(
            """
            UPDATE mail_rules
            SET category = ?, source = ?, enabled = ?
            WHERE id = ?
            """,
            (category, source, 1 if enabled else 0, existing["id"]),
        )
        row = await db.fetchone("SELECT * FROM mail_rules WHERE id = ?", (existing["id"],))
    else:
        rule_id = new_id()
        await db.execute(
            """
            INSERT INTO mail_rules (id, match_type, pattern, category, source, enabled, hit_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (rule_id, match_type, norm, category, source, 1 if enabled else 0, utc_now_iso()),
        )
        row = await db.fetchone("SELECT * FROM mail_rules WHERE id = ?", (rule_id,))
    assert row is not None
    return _public_rule(row)


async def delete_rule(db: Database, rule_id: str) -> bool:
    cursor = await db.execute("DELETE FROM mail_rules WHERE id = ?", (rule_id,))
    return (cursor.rowcount or 0) > 0


async def match_rule(
    db: Database,
    *,
    sender_email: str | None,
    sender_domain: str | None,
    subject: str,
) -> dict[str, Any] | None:
    """Match an incoming message against enabled rules before invoking the LLM.

    Strict precedence: `sender_email` > `sender_domain` > `subject_contains`.
    Increments `hit_count` when a rule matches.
    """
    rows = await db.fetchall(
        "SELECT * FROM mail_rules WHERE enabled = 1"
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
) -> list[dict[str, Any]]:
    """Aggregate frequent senders with safe `https://` unsubscribe URLs and rule status."""
    clauses: list[str] = []
    params: list[Any] = []
    if category:
        clauses.append("category = ?")
        params.append(category)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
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

    rules = await db.fetchall("SELECT id, match_type, pattern, category FROM mail_rules WHERE enabled = 1")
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
