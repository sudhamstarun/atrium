"""Audit log inspection endpoint."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query, Request

router = APIRouter(prefix="/v1/audit", tags=["audit"])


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
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    db = request.app.state.db
    clauses: list[str] = []
    params: list[Any] = []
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
