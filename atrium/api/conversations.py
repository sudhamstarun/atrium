"""Conversation history CRUD endpoints."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from atrium.core.approvals import record_audit
from atrium.core.auth import AuthForbiddenError, AuthPrincipal, require_principal, require_scope

router = APIRouter(prefix="/v1/conversations", tags=["conversations"])


def _req_chat_scope() -> AuthPrincipal:
    principal = require_principal()
    try:
        return require_scope("chat", principal)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _deserialize_message(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    for col, key in (("tool_calls_json", "tool_calls"), ("meta_json", "meta")):
        raw = item.pop(col, None)
        if raw:
            try:
                item[key] = json.loads(raw)
            except json.JSONDecodeError:
                item[key] = raw
        else:
            item[key] = None
    return item


@router.get("")
async def list_conversations(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    principal = _req_chat_scope()
    db = request.app.state.db
    rows = await db.fetchall(
        """
        SELECT c.id, c.title, c.model, c.created_at, c.updated_at,
               COUNT(m.id) AS message_count
        FROM conversations c
        LEFT JOIN messages m ON m.conversation_id = c.id
        WHERE c.user_id = ?
        GROUP BY c.id
        ORDER BY c.updated_at DESC
        LIMIT ?
        """,
        (principal.user_id, limit),
    )
    return {"conversations": rows}


@router.get("/{conversation_id}")
async def get_conversation(request: Request, conversation_id: str) -> dict[str, Any]:
    principal = _req_chat_scope()
    db = request.app.state.db
    conv = await db.fetchone(
        "SELECT * FROM conversations WHERE id = ? AND user_id = ?",
        (conversation_id, principal.user_id),
    )
    if conv is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id!r} not found.")
    rows = await db.fetchall(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY seq ASC",
        (conversation_id,),
    )
    return {
        "conversation": conv,
        "messages": [_deserialize_message(row) for row in rows],
    }


@router.delete("/{conversation_id}")
async def delete_conversation(request: Request, conversation_id: str) -> dict[str, Any]:
    principal = _req_chat_scope()
    db = request.app.state.db
    conv = await db.fetchone(
        "SELECT id FROM conversations WHERE id = ? AND user_id = ?",
        (conversation_id, principal.user_id),
    )
    if conv is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id!r} not found.")
    await db.execute(
        "DELETE FROM conversations WHERE id = ? AND user_id = ?",
        (conversation_id, principal.user_id),
    )
    await record_audit(
        db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="chat",
        action="conversation.deleted",
        target_type="conversation",
        target_id=conversation_id,
        status="ok",
    )
    return {"deleted": True, "id": conversation_id}
