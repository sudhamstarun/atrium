"""SSE chat streaming, multi-turn tool-call loop, and SQLite persistence tests."""

from __future__ import annotations

import json

import httpx

from tests.conftest import (
    AUTH_HEADERS,
    make_ollama_transport,
    make_sse_bytes,
    parse_sse_events,
)


async def test_chat_sse_multi_turn_tool_loop_and_persistence(make_client) -> None:
    seen_requests: list[dict] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(body)

        if len(seen_requests) == 1:
            # Verify tools are sent using strict OpenAI naming (module__tool).
            tool_names = [t["function"]["name"] for t in body.get("tools", [])]
            assert "system__get_current_time" in tool_names
            assert "system__get_server_status" in tool_names

            # Turn 0: request a tool call in streamed deltas.
            sse = make_sse_bytes(
                [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_time_1",
                                            "type": "function",
                                            "function": {
                                                "name": "system__get_current_time",
                                                "arguments": '{"timezone": "UT',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "function": {"arguments": 'C"}'},
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                    {
                        "choices": [],
                        "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
                    },
                ]
            )
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

        # Turn 1: assert tool result was fed back into messages.
        tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["tool_call_id"] == "call_time_1"
        tool_payload = json.loads(tool_msgs[0]["content"])
        assert tool_payload["timezone"] == "UTC"

        sse = make_sse_bytes(
            [
                {"choices": [{"index": 0, "delta": {"content": "It is "}, "finish_reason": None}]},
                {
                    "choices": [
                        {"index": 0, "delta": {"content": tool_payload["time"] + " UTC."}, "finish_reason": "stop"}
                    ]
                },
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                },
            ]
        )
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    client, app = await make_client(transport=make_ollama_transport(chat_handler=chat_handler))

    resp = await client.post(
        "/v1/chat",
        headers=AUTH_HEADERS,
        json={"message": "What time is it in UTC?"},
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]

    events = parse_sse_events(resp.text)
    event_names = [name for name, _ in events]
    assert event_names == ["tool_call", "tool_result", "delta", "delta", "done"]

    tc_data = events[0][1]
    assert tc_data["name"] == "system.get_current_time"
    assert tc_data["arguments"] == {"timezone": "UTC"}
    assert tc_data["read_only"] is True

    tr_data = events[1][1]
    assert tr_data["status"] == "ok"
    assert tr_data["result"]["timezone"] == "UTC"

    done_data = events[4][1]
    conv_id = done_data["conversation_id"]
    assert done_data["turns"] == 2
    assert done_data["usage"] == {"prompt_tokens": 80, "completion_tokens": 22, "total_tokens": 102}

    # Verify SQLite persistence via conversations API.
    list_resp = await client.get("/v1/conversations", headers=AUTH_HEADERS)
    assert list_resp.status_code == 200
    convs = list_resp.json()["conversations"]
    assert len(convs) == 1
    assert convs[0]["id"] == conv_id
    assert convs[0]["message_count"] == 5  # system, user, assistant(tool_call), tool, assistant

    get_resp = await client.get(f"/v1/conversations/{conv_id}", headers=AUTH_HEADERS)
    assert get_resp.status_code == 200
    roles = [m["role"] for m in get_resp.json()["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]

    # Verify tool execution was audited.
    audit_rows = await app.state.db.fetchall("SELECT * FROM audit_log WHERE action = 'tool.executed'")
    assert len(audit_rows) == 1
    assert audit_rows[0]["target_id"] == "system.get_current_time"
    assert audit_rows[0]["status"] == "ok"

    # Delete conversation and verify 404 thereafter.
    del_resp = await client.delete(f"/v1/conversations/{conv_id}", headers=AUTH_HEADERS)
    assert del_resp.status_code == 200
    assert (await client.get(f"/v1/conversations/{conv_id}", headers=AUTH_HEADERS)).status_code == 404


async def test_chat_returns_503_when_ollama_down(make_client) -> None:
    client, _ = await make_client(transport=make_ollama_transport(reachable=False))
    resp = await client.post("/v1/chat", headers=AUTH_HEADERS, json={"message": "Hello"})
    assert resp.status_code == 503
    assert "llm-ctl on" in resp.json()["detail"]


async def test_chat_unknown_conversation_returns_404(make_client) -> None:
    client, _ = await make_client()
    resp = await client.post(
        "/v1/chat",
        headers=AUTH_HEADERS,
        json={"conversation_id": "does-not-exist", "message": "Hello"},
    )
    assert resp.status_code == 404
