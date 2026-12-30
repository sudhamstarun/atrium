"""Approval queue lifecycle and audit log tests."""

from __future__ import annotations

from atrium.core.approvals import create_approval
from tests.conftest import AUTH_HEADERS


async def test_approvals_approve_reject_conflict_and_audit(make_client) -> None:
    client, app = await make_client()

    item_a = await create_approval(
        app.state.db,
        module="inbox",
        action="inbox.move_message",
        summary="Move receipt email to Finance/Receipts",
        payload={"message_id": "msg_1", "folder": "Finance/Receipts"},
        actor="scheduler:test",
    )
    item_b = await create_approval(
        app.state.db,
        module="docs",
        action="docs.write_note",
        summary="Create daily digest note",
        payload={"path": "Daily/2026-12-30.md"},
        actor="scheduler:test",
    )

    # List pending
    pending_resp = await client.get("/v1/approvals?status=pending", headers=AUTH_HEADERS)
    assert pending_resp.status_code == 200
    assert {a["id"] for a in pending_resp.json()["approvals"]} == {item_a["id"], item_b["id"]}

    # Approve item A
    approve_resp = await client.post(
        f"/v1/approvals/{item_a['id']}/approve",
        headers=AUTH_HEADERS,
        json={"note": "Looks right", "decided_by": "android"},
    )
    assert approve_resp.status_code == 200
    approved = approve_resp.json()["approval"]
    assert approved["status"] == "approved"
    assert approved["decision_note"] == "Looks right"
    assert approved["decided_by"] == "android"
    assert approved["decided_at"] is not None

    # Double decision returns 409
    conflict_resp = await client.post(f"/v1/approvals/{item_a['id']}/reject", headers=AUTH_HEADERS)
    assert conflict_resp.status_code == 409

    # Reject item B
    reject_resp = await client.post(
        f"/v1/approvals/{item_b['id']}/reject",
        headers=AUTH_HEADERS,
        json={"note": "Skip today"},
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["approval"]["status"] == "rejected"

    # Unknown approval returns 404
    missing_resp = await client.post("/v1/approvals/nonexistent/approve", headers=AUTH_HEADERS)
    assert missing_resp.status_code == 404

    # Verify audit trail captured creation + both decisions
    audit_rows = await app.state.db.fetchall("SELECT action, target_id FROM audit_log ORDER BY id ASC")
    pairs = [(r["action"], r["target_id"]) for r in audit_rows]
    assert ("approval.created", item_a["id"]) in pairs
    assert ("approval.created", item_b["id"]) in pairs
    assert ("approval.approved", item_a["id"]) in pairs
    assert ("approval.rejected", item_b["id"]) in pairs
