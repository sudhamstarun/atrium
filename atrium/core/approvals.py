"""Safety primitives: approval queue lifecycle and immutable audit logging."""

from __future__ import annotations

import json
from typing import Any, Literal

from atrium.core.auth import ADMIN_USER_ID, get_current_principal
from atrium.core.db import Database, new_id, utc_now_iso

ApprovalStatus = Literal["pending", "approved", "rejected"]
AuditStatus = Literal["ok", "error", "denied"]


class ApprovalConflictError(RuntimeError):
    """Raised when attempting to decide an approval that is no longer pending."""


def _resolve_user_id(explicit_user_id: str | None) -> str:
    if explicit_user_id:
        return explicit_user_id
    principal = get_current_principal()
    return principal.user_id if principal is not None else ADMIN_USER_ID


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
    user_id: str | None = None,
) -> None:
    """Append a user-scoped entry to `audit_log`."""
    owner_id = _resolve_user_id(user_id)
    await db.execute(
        """
        INSERT INTO audit_log (user_id, actor, module, action, target_type, target_id, status, detail_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            owner_id,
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
    user_id: str | None = None,
) -> dict[str, Any]:
    """Queue a proposed side-effecting action scoped to `user_id`."""
    owner_id = _resolve_user_id(user_id)
    approval_id = new_id()
    now = utc_now_iso()
    await db.execute(
        """
        INSERT INTO approvals (
            id, user_id, module, action, summary, payload_json, status, conversation_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
        """,
        (approval_id, owner_id, module, action, summary, json.dumps(payload), conversation_id, now),
    )
    await record_audit(
        db,
        user_id=owner_id,
        actor=actor,
        module=module,
        action="approval.created",
        target_type="approval",
        target_id=approval_id,
        status="ok",
        detail={"proposed_action": action, "summary": summary},
    )
    row = await get_approval(db, approval_id, user_id=owner_id)
    assert row is not None
    return row


async def get_approval(
    db: Database,
    approval_id: str,
    *,
    user_id: str | None = None,
) -> dict[str, Any] | None:
    if user_id is not None:
        row = await db.fetchone(
            "SELECT * FROM approvals WHERE id = ? AND user_id = ?",
            (approval_id, user_id),
        )
    else:
        row = await db.fetchone("SELECT * FROM approvals WHERE id = ?", (approval_id,))
    return _deserialize_approval(row) if row is not None else None


async def list_approvals(
    db: Database,
    *,
    status: ApprovalStatus | None = None,
    user_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(user_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = await db.fetchall(
        f"SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT ?",
        tuple(params),
    )
    return [_deserialize_approval(row) for row in rows]


async def decide_approval(
    db: Database,
    approval_id: str,
    *,
    decision: Literal["approved", "rejected"],
    decided_by: str,
    note: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any] | None:
    """Transition a pending approval to approved or rejected and write an audit entry."""
    if user_id is not None:
        existing = await db.fetchone(
            "SELECT * FROM approvals WHERE id = ? AND user_id = ?",
            (approval_id, user_id),
        )
    else:
        existing = await db.fetchone("SELECT * FROM approvals WHERE id = ?", (approval_id,))
    if existing is None:
        return None
    if existing["status"] != "pending":
        raise ApprovalConflictError(
            f"Approval {approval_id} is already '{existing['status']}'."
        )

    now = utc_now_iso()
    if user_id is not None:
        cursor = await db.execute(
            """
            UPDATE approvals
            SET status = ?, decision_note = ?, decided_by = ?, decided_at = ?
            WHERE id = ? AND user_id = ? AND status = 'pending'
            """,
            (decision, note, decided_by, now, approval_id, user_id),
        )
    else:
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
        user_id=existing["user_id"],
        actor=decided_by,
        module=existing["module"],
        action=f"approval.{decision}",
        target_type="approval",
        target_id=approval_id,
        status="ok",
        detail={"proposed_action": existing["action"], "note": note},
    )
    return await get_approval(db, approval_id, user_id=user_id)
