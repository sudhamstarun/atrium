"""SSE streaming chat endpoint with multi-turn tool execution & SQLite persistence."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from atrium.core.approvals import record_audit
from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.llm import (
    OllamaRequestError,
    OllamaUnavailableError,
    Priority,
    StreamResult,
)
from atrium.core.registry import ModuleRegistry

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/chat", tags=["chat"])


class ChatRequest(BaseModel):
    conversation_id: str | None = None
    message: str = Field(min_length=1)
    model: str | None = None
    system_prompt: str | None = None
    enable_tools: bool = True


def _sse_event(event: str, data: dict[str, Any]) -> dict[str, str]:
    return {"event": event, "data": json.dumps(data, ensure_ascii=False)}


def _build_openai_messages(db_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for row in db_rows:
        role = row["role"]
        if role == "tool":
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": row["tool_call_id"] or "",
                    "name": row["tool_name"] or "",
                    "content": row["content"] or "",
                }
            )
            continue
        msg: dict[str, Any] = {"role": role}
        if row["content"] is not None:
            msg["content"] = row["content"]
        elif role == "assistant":
            msg["content"] = ""
        if role == "assistant" and row["tool_calls_json"]:
            try:
                msg["tool_calls"] = json.loads(row["tool_calls_json"])
            except json.JSONDecodeError:
                pass
        messages.append(msg)
    return messages


def _merge_usage(acc: dict[str, int], extra: dict[str, int] | None) -> dict[str, int]:
    if not extra:
        return acc
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        acc[key] = acc.get(key, 0) + int(extra.get(key, 0))
    return acc


def _parse_tool_args(raw_args: str) -> dict[str, Any]:
    if not raw_args or not raw_args.strip():
        return {}
    parsed = json.loads(raw_args)
    if not isinstance(parsed, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    return parsed


async def _append_message(
    db: Database,
    *,
    conversation_id: str,
    seq: int,
    role: str,
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    tool_call_id: str | None = None,
    tool_name: str | None = None,
    meta: dict[str, Any] | None = None,
    message_id: str | None = None,
) -> str:
    mid = message_id or new_id()
    now = utc_now_iso()
    await db.execute(
        """
        INSERT INTO messages (
            id, conversation_id, seq, role, content,
            tool_calls_json, tool_call_id, tool_name, meta_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mid,
            conversation_id,
            seq,
            role,
            content,
            json.dumps(tool_calls) if tool_calls is not None else None,
            tool_call_id,
            tool_name,
            json.dumps(meta) if meta is not None else None,
            now,
        ),
    )
    await db.execute(
        "UPDATE conversations SET updated_at = ? WHERE id = ?",
        (now, conversation_id),
    )
    return mid


@router.post("")
async def chat(request: Request, body: ChatRequest) -> EventSourceResponse:
    db: Database = request.app.state.db
    llm = request.app.state.llm
    registry: ModuleRegistry = request.app.state.registry
    settings = request.app.state.settings

    is_new_conversation = body.conversation_id is None
    if not is_new_conversation:
        conv = await db.fetchone(
            "SELECT * FROM conversations WHERE id = ?",
            (body.conversation_id,),
        )
        if conv is None:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation {body.conversation_id!r} not found.",
            )
        conversation_id = conv["id"]
        model = body.model or conv["model"]
        existing_rows = await db.fetchall(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY seq ASC",
            (conversation_id,),
        )
        openai_messages = _build_openai_messages(existing_rows)
        next_seq = (existing_rows[-1]["seq"] + 1) if existing_rows else 0
    else:
        conversation_id = new_id()
        model = body.model or settings.model
        system_prompt = body.system_prompt or settings.default_system_prompt
        openai_messages = [{"role": "system", "content": system_prompt}]
        next_seq = 0

    openai_messages.append({"role": "user", "content": body.message})
    tools_schema = registry.openai_tools() if body.enable_tools else None

    # Advance turn 0 until the first event arrives BEFORE starting SSE so that
    # unreachable Ollama surfaces cleanly as HTTP 503.
    first_stream = llm.stream_chat_completion(
        model=model,
        messages=openai_messages,
        tools=tools_schema,
        priority=Priority.HIGH,
    )
    try:
        first_event = await first_stream.__anext__()
    except StopAsyncIteration:
        first_event = {"type": "result", "result": StreamResult(finish_reason="stop")}
    except OllamaUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OllamaRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Persist conversation & user turn now that Ollama accepted the request.
    if is_new_conversation:
        now = utc_now_iso()
        title = body.message.strip().splitlines()[0][:80]
        await db.execute(
            """
            INSERT INTO conversations (id, title, model, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (conversation_id, title, model, now, now),
        )
        await _append_message(
            db,
            conversation_id=conversation_id,
            seq=next_seq,
            role="system",
            content=openai_messages[0]["content"],
        )
        next_seq += 1

    await _append_message(
        db,
        conversation_id=conversation_id,
        seq=next_seq,
        role="user",
        content=body.message,
    )
    next_seq += 1

    async def event_generator() -> AsyncIterator[dict[str, str]]:
        nonlocal next_seq
        usage_total: dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        last_message_id = ""
        max_iterations = settings.max_tool_iterations

        try:
            for turn in range(max_iterations):
                assistant_msg_id = new_id()
                turn_result = StreamResult()

                if turn == 0:
                    pending: dict[str, Any] | None = first_event
                    stream = first_stream
                else:
                    pending = None
                    stream = llm.stream_chat_completion(
                        model=model,
                        messages=openai_messages,
                        tools=tools_schema,
                        priority=Priority.HIGH,
                    )

                try:
                    if pending is not None:
                        if pending["type"] == "delta":
                            yield _sse_event(
                                "delta",
                                {
                                    "conversation_id": conversation_id,
                                    "message_id": assistant_msg_id,
                                    "content": pending["content"],
                                    "turn": turn,
                                },
                            )
                        elif pending["type"] == "result":
                            turn_result = pending["result"]

                    if pending is None or pending["type"] != "result":
                        async for evt in stream:
                            if evt["type"] == "delta":
                                yield _sse_event(
                                    "delta",
                                    {
                                        "conversation_id": conversation_id,
                                        "message_id": assistant_msg_id,
                                        "content": evt["content"],
                                        "turn": turn,
                                    },
                                )
                            elif evt["type"] == "result":
                                turn_result = evt["result"]
                finally:
                    await stream.aclose()

                _merge_usage(usage_total, turn_result.usage)

                await _append_message(
                    db,
                    conversation_id=conversation_id,
                    seq=next_seq,
                    role="assistant",
                    content=turn_result.content or None,
                    tool_calls=turn_result.tool_calls or None,
                    meta={"usage": turn_result.usage, "finish_reason": turn_result.finish_reason},
                    message_id=assistant_msg_id,
                )
                next_seq += 1
                last_message_id = assistant_msg_id

                assistant_openai_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": turn_result.content or "",
                }
                if turn_result.tool_calls:
                    assistant_openai_msg["tool_calls"] = turn_result.tool_calls
                openai_messages.append(assistant_openai_msg)

                if not turn_result.tool_calls:
                    yield _sse_event(
                        "done",
                        {
                            "conversation_id": conversation_id,
                            "message_id": last_message_id,
                            "model": model,
                            "turns": turn + 1,
                            "usage": usage_total,
                            "finish_reason": turn_result.finish_reason or "stop",
                        },
                    )
                    return

                # Execute requested tools sequentially and append tool turns.
                for tc in turn_result.tool_calls:
                    call_id = tc.get("id") or new_id()
                    fn = tc.get("function") or {}
                    raw_name = fn.get("name", "")
                    raw_args = fn.get("arguments", "{}")
                    tool_def = registry.resolve_tool(raw_name)
                    display_name = tool_def.full_name if tool_def else raw_name

                    try:
                        parsed_args = _parse_tool_args(raw_args)
                    except (json.JSONDecodeError, ValueError) as exc:
                        parsed_args = {}
                        yield _sse_event(
                            "tool_call",
                            {
                                "conversation_id": conversation_id,
                                "call_id": call_id,
                                "name": display_name,
                                "arguments": {},
                                "read_only": tool_def.read_only if tool_def else True,
                                "turn": turn,
                            },
                        )
                        err_payload = {"error": f"Invalid tool arguments: {exc}"}
                        await record_audit(
                            db,
                            actor="chat:user",
                            module=tool_def.module if tool_def else None,
                            action="tool.executed",
                            target_type="tool",
                            target_id=display_name,
                            status="error",
                            detail={"call_id": call_id, "error": str(exc)},
                        )
                        yield _sse_event(
                            "tool_result",
                            {
                                "conversation_id": conversation_id,
                                "call_id": call_id,
                                "name": display_name,
                                "status": "error",
                                "result": err_payload,
                                "duration_ms": 0,
                                "turn": turn,
                            },
                        )
                        result_str = json.dumps(err_payload)
                        await _append_message(
                            db,
                            conversation_id=conversation_id,
                            seq=next_seq,
                            role="tool",
                            content=result_str,
                            tool_call_id=call_id,
                            tool_name=raw_name,
                        )
                        next_seq += 1
                        openai_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "name": raw_name,
                                "content": result_str,
                            }
                        )
                        continue

                    yield _sse_event(
                        "tool_call",
                        {
                            "conversation_id": conversation_id,
                            "call_id": call_id,
                            "name": display_name,
                            "arguments": parsed_args,
                            "read_only": tool_def.read_only if tool_def else True,
                            "turn": turn,
                        },
                    )

                    t0 = time.monotonic()
                    if tool_def is None:
                        status = "error"
                        tool_result: Any = {"error": f"Unknown tool: {raw_name}"}
                    else:
                        try:
                            tool_result = await tool_def.handler(parsed_args)
                            status = "ok"
                        except Exception as exc:
                            logger.exception("Tool %s failed", display_name)
                            status = "error"
                            tool_result = {"error": str(exc)}
                    duration_ms = int((time.monotonic() - t0) * 1000)

                    await record_audit(
                        db,
                        actor="chat:user",
                        module=tool_def.module if tool_def else None,
                        action="tool.executed",
                        target_type="tool",
                        target_id=display_name,
                        status=status,
                        detail={
                            "call_id": call_id,
                            "read_only": tool_def.read_only if tool_def else None,
                            "arguments": parsed_args,
                            "duration_ms": duration_ms,
                        },
                    )

                    yield _sse_event(
                        "tool_result",
                        {
                            "conversation_id": conversation_id,
                            "call_id": call_id,
                            "name": display_name,
                            "status": status,
                            "result": tool_result,
                            "duration_ms": duration_ms,
                            "turn": turn,
                        },
                    )

                    result_str = json.dumps(tool_result, ensure_ascii=False, default=str)
                    await _append_message(
                        db,
                        conversation_id=conversation_id,
                        seq=next_seq,
                        role="tool",
                        content=result_str,
                        tool_call_id=call_id,
                        tool_name=raw_name,
                        meta={"duration_ms": duration_ms, "status": status},
                    )
                    next_seq += 1
                    openai_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "name": raw_name,
                            "content": result_str,
                        }
                    )

            yield _sse_event(
                "error",
                {
                    "code": "max_tool_iterations",
                    "message": f"Exceeded maximum tool-call iterations ({max_iterations}).",
                    "recoverable": False,
                    "conversation_id": conversation_id,
                },
            )
        except OllamaUnavailableError as exc:
            yield _sse_event(
                "error",
                {
                    "code": "ollama_unavailable",
                    "message": str(exc),
                    "recoverable": True,
                    "conversation_id": conversation_id,
                },
            )
        except OllamaRequestError as exc:
            yield _sse_event(
                "error",
                {
                    "code": "ollama_error",
                    "message": str(exc),
                    "recoverable": False,
                    "conversation_id": conversation_id,
                },
            )
        except Exception as exc:
            logger.exception("Unhandled error in chat SSE stream")
            yield _sse_event(
                "error",
                {
                    "code": "internal_error",
                    "message": str(exc),
                    "recoverable": False,
                    "conversation_id": conversation_id,
                },
            )

    return EventSourceResponse(event_generator())
