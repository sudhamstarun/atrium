"""Safety primitives: approval queue lifecycle and immutable audit logging."""

from __future__ import annotations

import json
from typing import Any, Literal

from atrium.core.db import Database, new_id, utc_now_iso

ApprovalStatus = Literal["pending", "approved", "rejected"]
AuditStatus = Literal["ok", "error", "denied"]


class ApprovalConflictError(RuntimeError):
    """Raised when attempting to decide an approval that is no longer pending."""


async def record_audit(
    db: Database,
    *,
    actor: str,
    action: str,
    status: AuditStatus = "ok",
    module: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append an entry to `audit_log`."""
    await db.execute(
        """
        INSERT INTO audit_log (actor, module, action, target_type, target_id, status, detail_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            actor,
            module,
            action,
            target_type,
            target_id,
            status,
            json.dumps(detail) if detail is not None else None,
            utc_now_iso(),
        ),
    )


def _deserialize_approval(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    raw_payload = out.pop("payload_json", "{}")
    try:
        out["payload"] = json.loads(raw_payload) if raw_payload else {}
    except json.JSONDecodeError:
        out["payload"] = {}
    return out


async def create_approval(
    db: Database,
    *,
    module: str,
    action: str,
    summary: str,
    payload: dict[str, Any],
    conversation_id: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Queue a proposed side-effecting action for explicit user approval."""
    approval_id = new_id()
    now = utc_now_iso()
    await db.execute(
        """
        INSERT INTO approvals (
            id, module, action, summary, payload_json, status, conversation_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
        """,
        (approval_id, module, action, summary, json.dumps(payload), conversation_id, now),
    )
    await record_audit(
        db,
        actor=actor,
        module=module,
        action="approval.created",
        target_type="approval",
        target_id=approval_id,
        status="ok",
        detail={"proposed_action": action, "summary": summary},
    )
    row = await get_approval(db, approval_id)
    assert row is not None
    return row


async def get_approval(db: Database, approval_id: str) -> dict[str, Any] | None:
    row = await db.fetchone("SELECT * FROM approvals WHERE id = ?", (approval_id,))
    return _deserialize_approval(row) if row is not None else None


async def list_approvals(
    db: Database, *, status: ApprovalStatus | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    if status is not None:
        rows = await db.fetchall(
            "SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status, limit),
        )
    else:
        rows = await db.fetchall(
            "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
    return [_deserialize_approval(row) for row in rows]


async def decide_approval(
    db: Database,
    approval_id: str,
    *,
    decision: Literal["approved", "rejected"],
    decided_by: str,
    note: str | None = None,
) -> dict[str, Any] | None:
    """Transition a pending approval to approved or rejected and write an audit entry.

    Returns None if the approval does not exist. Raises ApprovalConflictError if already decided.
    """
    existing = await db.fetchone("SELECT * FROM approvals WHERE id = ?", (approval_id,))
    if existing is None:
        return None
    if existing["status"] != "pending":
        raise ApprovalConflictError(
            f"Approval {approval_id} is already '{existing['status']}'."
        )

    now = utc_now_iso()
    cursor = await db.execute(
        """
        UPDATE approvals
        SET status = ?, decision_note = ?, decided_by = ?, decided_at = ?
        WHERE id = ? AND status = 'pending'
        """,
        (decision, note, decided_by, now, approval_id),
    )
    if cursor.rowcount == 0:
        raise ApprovalConflictError(f"Approval {approval_id} was already decided.")

    await record_audit(
        db,
        actor=decided_by,
        module=existing["module"],
        action=f"approval.{decision}",
        target_type="approval",
        target_id=approval_id,
        status="ok",
        detail={"proposed_action": existing["action"], "note": note},
    )
    return await get_approval(db, approval_id)
