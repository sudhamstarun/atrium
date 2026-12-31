"""Approval gate endpoints for side-effecting proposals."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from atrium.core.approvals import (
    ApprovalConflictError,
    ApprovalStatus,
    decide_approval,
    list_approvals,
)
from atrium.core.auth import AuthForbiddenError, AuthPrincipal, require_principal, require_scope

router = APIRouter(prefix="/v1/approvals", tags=["approvals"])


def _req_approvals_scope() -> AuthPrincipal:
    principal = require_principal()
    try:
        return require_scope("approvals", principal)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


class ApprovalDecisionRequest(BaseModel):
    note: str | None = None
    decided_by: str | None = None


@router.get("")
async def get_approvals(
    request: Request,
    status: ApprovalStatus | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    principal = _req_approvals_scope()
    db = request.app.state.db
    items = await list_approvals(db, status=status, user_id=principal.user_id, limit=limit)
    return {"approvals": items}


@router.post("/{approval_id}/approve")
async def approve_item(
    request: Request,
    approval_id: str,
    body: ApprovalDecisionRequest | None = None,
) -> dict[str, Any]:
    principal = _req_approvals_scope()
    db = request.app.state.db
    req = body or ApprovalDecisionRequest()
    try:
        updated = await decide_approval(
            db,
            approval_id,
            decision="approved",
            decided_by=req.decided_by or principal.actor,
            note=req.note,
            user_id=principal.user_id,
        )
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id!r} not found.")

    execution = None
    registry = getattr(request.app.state, "registry", None)
    if registry is not None:
        execution = await registry.execute_approved_tool(
            updated["action"],
            updated.get("payload") or {},
            db=db,
            actor=req.decided_by or principal.actor,
            approval_id=updated["id"],
            user_id=principal.user_id,
        )
    response: dict[str, Any] = {"approval": updated}
    if execution is not None:
        response["execution"] = execution
    return response


@router.post("/{approval_id}/reject")
async def reject_item(
    request: Request,
    approval_id: str,
    body: ApprovalDecisionRequest | None = None,
) -> dict[str, Any]:
    principal = _req_approvals_scope()
    db = request.app.state.db
    req = body or ApprovalDecisionRequest()
    try:
        updated = await decide_approval(
            db,
            approval_id,
            decision="rejected",
            decided_by=req.decided_by or principal.actor,
            note=req.note,
            user_id=principal.user_id,
        )
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Approval {approval_id!r} not found.")
    return {"approval": updated}
