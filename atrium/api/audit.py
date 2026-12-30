"""Audit log inspection endpoint."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from atrium.core.auth import AuthForbiddenError, AuthPrincipal, require_principal, require_scope

router = APIRouter(prefix="/v1/audit", tags=["audit"])


def _req_audit_scope() -> AuthPrincipal:
    principal = require_principal()
    try:
        return require_scope("audit", principal)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _deserialize_audit(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("detail_json", None)
    if raw:
        try:
            item["detail"] = json.loads(raw)
        except json.JSONDecodeError:
            item["detail"] = raw
    else:
        item["detail"] = None
    return item


@router.get("")
async def list_audit(
    request: Request,
    module: str | None = Query(default=None),
    actor: str | None = Query(default=None),
    all_users: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    principal = _req_audit_scope()
    db = request.app.state.db
    clauses: list[str] = []
    params: list[Any] = []
    if not (all_users and principal.is_admin):
        clauses.append("user_id = ?")
        params.append(principal.user_id)
    if module:
        clauses.append("module = ?")
        params.append(module)
    if actor:
        clauses.append("actor = ?")
        params.append(actor)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = await db.fetchall(
        f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ?",
        tuple(params),
    )
    return {"entries": [_deserialize_audit(row) for row in rows]}
