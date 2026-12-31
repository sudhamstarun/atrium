"""Tests for Streamable HTTP MCP server, Bearer auth, resources, and Approval Firewall."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from atrium.core.registry import AtriumModule, ToolDef
from tests.conftest import AUTH_HEADERS, make_settings

MCP_HEADERS = {
    **AUTH_HEADERS,
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


class _DummyWriteModule(AtriumModule):
    name = "dummy"
    description = "Test module with a mutating tool."

    def __init__(self) -> None:
        self.write_executed = False

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef(
                module=self.name,
                name="dangerous_write",
                description="Mutate state (must be gated by Approval Firewall).",
                parameters={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                },
                handler=self._write_handler,
                read_only=False,
            )
        ]

    async def _write_handler(self, args: dict[str, Any]) -> dict[str, Any]:
        self.write_executed = True
        return {"mutated": args}


async def _mcp_rpc(client, method: str, params: dict[str, Any] | None = None, req_id: int = 1) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    resp = await client.post("/mcp", headers=MCP_HEADERS, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_mcp_requires_bearer_auth_and_fails_closed(make_client, tmp_path: Path) -> None:
    client, _ = await make_client()
    resp = await client.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == "Bearer"

    resp_bad = await client.post(
        "/mcp",
        headers={"Authorization": "Bearer wrong", "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp_bad.status_code == 401

    cfg_no_tok = make_settings(tmp_path / "notok", api_token=None, keyring_enabled=False)
    client_no_tok, _ = await make_client(settings=cfg_no_tok)
    resp_503 = await client_no_tok.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp_503.status_code == 503


async def test_mcp_tools_resources_firewall_and_audit(make_client) -> None:
    dummy = _DummyWriteModule()
    client, _ = await make_client(extra_modules=[dummy])

    # Initialize
    init_res = await _mcp_rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0.1"},
        },
    )
    assert "result" in init_res

    # list_tools mirrors ModuleRegistry dynamically
    tools_res = await _mcp_rpc(client, "tools/list", req_id=2)
    tool_names = {t["name"] for t in tools_res["result"]["tools"]}
    assert {
        "system.get_server_status",
        "system.get_current_time",
        "mail.list_accounts",
        "mail.list_folders",
        "mail.find_messages",
        "mail.fetch_message",
        "mail.fetch_attachment",
        "mail.apply_labels",
        "mail.file_message",
        "mail.compose_draft",
        "mail.list_rules",
        "mail.set_rule",
        "mail.run_autopilot",
        "dummy.dangerous_write",
    } <= tool_names
    for retired in (
        "mail.search_items",
        "mail.get_item",
        "mail.draft_reply",
        "mail.push_draft",
        "mail.list_noisy_senders",
        "mail.add_rule",
        "mail.trigger_sync",
    ):
        assert retired not in tool_names

    # list_resources exposes canonical URIs
    res_list = await _mcp_rpc(client, "resources/list", req_id=3)
    uris = {r["uri"] for r in res_list["result"]["resources"]}
    assert {"atrium://system/status", "atrium://jobs/recent", "atrium://mail/digest"} <= uris

    # read_resource works
    read_res = await _mcp_rpc(client, "resources/read", {"uri": "atrium://system/status"}, req_id=4)
    status_json = json.loads(read_res["result"]["contents"][0]["text"])
    assert status_json["status"] == "ok"

    # read_only=True executes and writes to audit_log
    call_ro = await _mcp_rpc(
        client,
        "tools/call",
        {"name": "system.get_current_time", "arguments": {"timezone": "UTC"}},
        req_id=5,
    )
    ro_payload = json.loads(call_ro["result"]["content"][0]["text"])
    assert ro_payload["timezone"] == "UTC"
    assert call_ro["result"].get("isError", False) is False

    # read_only=False is intercepted by the Approval Firewall — handler MUST NOT run!
    call_rw = await _mcp_rpc(
        client,
        "tools/call",
        {"name": "dummy.dangerous_write", "arguments": {"target": "prod-db"}},
        req_id=6,
    )
    rw_payload = json.loads(call_rw["result"]["content"][0]["text"])
    assert rw_payload["status"] == "pending_approval"
    assert dummy.write_executed is False

    # Confirm pending approval was created
    approvals_resp = await client.get("/v1/approvals?status=pending", headers=AUTH_HEADERS)
    assert approvals_resp.status_code == 200
    approvals = approvals_resp.json()["approvals"]
    assert len(approvals) == 1
    assert approvals[0]["id"] == rw_payload["approval_id"]
    assert approvals[0]["action"] == "dummy.dangerous_write"
    assert approvals[0]["payload"] == {"target": "prod-db"}

    # Confirm audit API captured both the read execution and the blocked write
    audit_resp = await client.get("/v1/audit?actor=mcp:http&limit=20", headers=AUTH_HEADERS)
    assert audit_resp.status_code == 200
    entries = audit_resp.json()["entries"]
    actions = {(e["action"], e["target_id"], e["status"]) for e in entries}
    assert ("tool.executed", "system.get_current_time", "ok") in actions
    assert ("tool.approval_required", "dummy.dangerous_write", "denied") in actions
