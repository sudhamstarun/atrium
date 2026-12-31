"""End-to-end two-user row-level tenancy isolation tests across REST and MCP."""

from __future__ import annotations

import json
from pathlib import Path

from atrium.core.approvals import create_approval, record_audit
from atrium.core.auth import create_user_token
from atrium.core.db import utc_now_iso
from atrium.modules.mail.module import add_mail_account
from tests.conftest import make_settings


async def _seed_member(db, *, user_id: str, slug: str, email: str, name: str) -> dict[str, str]:
    await db.execute(
        "INSERT INTO users (id, slug, email, display_name, role, active, created_at) VALUES (?, ?, ?, ?, 'member', 1, ?)",
        (user_id, slug, email, name, utc_now_iso()),
    )
    _meta, raw_pat = await create_user_token(
        db,
        user_id=user_id,
        name=f"{slug}-agent",
        scopes=["mcp", "mail:read", "mail:write", "chat", "jobs", "approvals", "audit"],
    )
    return {
        "Authorization": f"Bearer {raw_pat}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


async def test_full_rest_and_mcp_tenancy_isolation_between_alice_and_bob(make_client, tmp_path: Path) -> None:
    client, app = await make_client(settings=make_settings(tmp_path))
    db = app.state.db

    alice_hdrs = await _seed_member(db, user_id="usr_alice", slug="alice", email="alice@example.com", name="Alice")
    bob_hdrs = await _seed_member(db, user_id="usr_bob", slug="bob", email="bob@example.com", name="Bob")

    # Both users can independently have a mail account labeled "gmail"!
    alice_acct = await add_mail_account(
        db,
        user_id="usr_alice",
        label="gmail",
        provider="imap",
        email_address="alice@gmail.com",
        secret_ref="op://Atrium/Mail - alice - gmail/password",
    )
    bob_acct = await add_mail_account(
        db,
        user_id="usr_bob",
        label="gmail",
        provider="imap",
        email_address="bob@gmail.com",
        secret_ref="op://Atrium/Mail - bob - gmail/password",
    )

    now = utc_now_iso()
    # Conversations
    await db.execute(
        "INSERT INTO conversations (id, user_id, title, model, created_at, updated_at) VALUES ('conv-alice', 'usr_alice', 'Alice Private Chat', 'qwen4:latest', ?, ?)",
        (now, now),
    )
    await db.execute(
        "INSERT INTO conversations (id, user_id, title, model, created_at, updated_at) VALUES ('conv-bob', 'usr_bob', 'Bob Private Chat', 'qwen4:latest', ?, ?)",
        (now, now),
    )

    # Mail items
    await db.execute(
        "INSERT INTO mail_items (id, user_id, account_id, external_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, triaged_at) "
        "VALUES ('mail-alice', 'usr_alice', ?, 'a1', 'Secret <secret@alice.ex>', 'secret@alice.ex', 'alice.ex', 'Alice Secret', 'Alice body', 'needs_attention', 0.99, 5, 'Alice secret summary', 0, ?)",
        (alice_acct["id"], now),
    )
    await db.execute(
        "INSERT INTO mail_items (id, user_id, account_id, external_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, triaged_at) "
        "VALUES ('mail-bob', 'usr_bob', ?, 'b1', 'Private <private@bob.ex>', 'private@bob.ex', 'bob.ex', 'Bob Private', 'Bob body', 'paper_trail', 0.99, 2, 'Bob receipt summary', 0, ?)",
        (bob_acct["id"], now),
    )

    # Drafts
    await db.execute(
        "INSERT INTO mail_drafts (id, user_id, item_id, account_id, to_address, subject, body_text, status, created_at) "
        "VALUES ('draft-alice', 'usr_alice', 'mail-alice', ?, 'secret@alice.ex', 'Re: Alice Secret', 'Alice draft', 'local', ?)",
        (alice_acct["id"], now),
    )

    # Identical rule patterns allowed per-user!
    r_alice = (
        await client.post(
            "/v1/mail/rules",
            headers=alice_hdrs,
            json={"match_type": "sender_domain", "pattern": "shared.example", "category": "reading"},
        )
    ).json()["rule"]
    r_bob = (
        await client.post(
            "/v1/mail/rules",
            headers=bob_hdrs,
            json={"match_type": "sender_domain", "pattern": "shared.example", "category": "noise"},
        )
    ).json()["rule"]
    assert r_alice["id"] != r_bob["id"]

    # Approvals & audit
    appr_alice = await create_approval(
        db,
        user_id="usr_alice",
        module="mail",
        action="mail.add_rule",
        summary="Alice rule",
        payload={},
        actor="mcp:alice",
    )
    await record_audit(db, user_id="usr_alice", actor="alice", module="test", action="alice.event")
    await record_audit(db, user_id="usr_bob", actor="bob", module="test", action="bob.event")

    # ---- REST isolation checks ----
    assert [c["id"] for c in (await client.get("/v1/conversations", headers=alice_hdrs)).json()["conversations"]] == ["conv-alice"]
    assert [c["id"] for c in (await client.get("/v1/conversations", headers=bob_hdrs)).json()["conversations"]] == ["conv-bob"]
    assert (await client.get("/v1/conversations/conv-alice", headers=bob_hdrs)).status_code == 404
    assert (await client.delete("/v1/conversations/conv-alice", headers=bob_hdrs)).status_code == 404

    assert [a["email_address"] for a in (await client.get("/v1/mail/accounts", headers=alice_hdrs)).json()["accounts"]] == ["alice@gmail.com"]
    assert [a["email_address"] for a in (await client.get("/v1/mail/accounts", headers=bob_hdrs)).json()["accounts"]] == ["bob@gmail.com"]

    assert [i["id"] for i in (await client.get("/v1/mail/items", headers=alice_hdrs)).json()["items"]] == ["mail-alice"]
    assert [i["id"] for i in (await client.get("/v1/mail/items", headers=bob_hdrs)).json()["items"]] == ["mail-bob"]
    assert (await client.get("/v1/mail/items/mail-alice", headers=bob_hdrs)).status_code == 404
    assert (await client.post("/v1/mail/items/mail-alice/dismiss", headers=bob_hdrs)).status_code == 404
    assert (
        await client.post("/v1/mail/items/mail-alice/category", headers=bob_hdrs, json={"category": "noise"})
    ).status_code == 404

    assert [r["id"] for r in (await client.get("/v1/mail/rules", headers=bob_hdrs)).json()["rules"]] == [r_bob["id"]]
    assert (await client.delete(f"/v1/mail/rules/{r_alice['id']}", headers=bob_hdrs)).status_code == 404

    assert (await client.get("/v1/mail/drafts", headers=bob_hdrs)).json()["drafts"] == []
    assert (await client.patch("/v1/mail/drafts/draft-alice", headers=bob_hdrs, json={"body_text": "pwn"})).status_code == 404
    assert (await client.post("/v1/mail/drafts/draft-alice/push", headers=bob_hdrs)).status_code == 404

    assert (await client.get("/v1/approvals", headers=bob_hdrs)).json()["approvals"] == []
    assert (await client.post(f"/v1/approvals/{appr_alice['id']}/approve", headers=bob_hdrs)).status_code == 404
    assert (await client.post(f"/v1/approvals/{appr_alice['id']}/reject", headers=bob_hdrs)).status_code == 404

    bob_audit_actions = {e["action"] for e in (await client.get("/v1/audit?all_users=true", headers=bob_hdrs)).json()["entries"]}
    assert "bob.event" in bob_audit_actions
    assert "alice.event" not in bob_audit_actions

    # ---- MCP isolation checks ----
    mcp_accts_bob = json.loads(
        (
            await client.post(
                "/mcp",
                headers=bob_hdrs,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mail.list_accounts", "arguments": {}}},
            )
        ).json()["result"]["content"][0]["text"]
    )
    assert [a["email_address"] for a in mcp_accts_bob["accounts"]] == ["bob@gmail.com"]

    mcp_digest_bob = json.loads(
        (
            await client.post(
                "/mcp",
                headers=bob_hdrs,
                json={"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "atrium://mail/digest"}},
            )
        ).json()["result"]["contents"][0]["text"]
    )
    assert [i["id"] for i in mcp_digest_bob["top_items"]] == ["mail-bob"]
    assert "Alice" not in json.dumps(mcp_digest_bob)

    mcp_rules_bob = json.loads(
        (
            await client.post(
                "/mcp",
                headers=bob_hdrs,
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mail.list_rules", "arguments": {}}},
            )
        ).json()["result"]["content"][0]["text"]
    )
    assert [r["category"] for r in mcp_rules_bob["rules"]] == ["noise"]

    res_bob = json.loads(
        (
            await client.post(
                "/mcp",
                headers=bob_hdrs,
                json={"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "atrium://mail/digest"}},
            )
        ).json()["result"]["contents"][0]["text"]
    )
    assert [i["id"] for i in res_bob["top_items"]] == ["mail-bob"]
    assert "Alice" not in json.dumps(res_bob)

    # Fix #1: Member CANNOT trigger mail.autopilot for another user or all users via /v1/jobs/*/run
    await db.execute(
        "INSERT INTO jobs (id, user_id, module, name, status, priority, payload_json, created_at) "
        "VALUES ('job-admin-secret', 'usr_admin', 'mail', 'autopilot', 'succeeded', 'low', '{}', ?)",
        (now,),
    )
    trig = await client.post(
        "/v1/jobs/mail.autopilot/run",
        headers=bob_hdrs,
        json={"payload": {"user_id": "usr_admin"}},
    )
    assert trig.status_code == 202
    bob_job_id = trig.json()["job_id"]
    bob_job = (await client.get(f"/v1/jobs/runs/{bob_job_id}", headers=bob_hdrs)).json()["run"]
    assert bob_job["payload"]["user_id"] == "usr_bob"

    # Empty payload also MUST be forced to bob's user_id (never None / all users)
    jobs_row = await db.fetchone("SELECT payload_json FROM jobs WHERE id = ?", (bob_job_id,))
    assert json.loads(jobs_row["payload_json"])["user_id"] == "usr_bob"

    # Fix #1: atrium://jobs/recent MUST NOT leak admin's job runs to Bob's MCP agent
    res_jobs_bob = json.loads(
        (
            await client.post(
                "/mcp",
                headers=bob_hdrs,
                json={"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "atrium://jobs/recent"}},
            )
        ).json()["result"]["contents"][0]["text"]
    )
    bob_run_ids = {r["id"] for r in res_jobs_bob["runs"]}
    assert "job-admin-secret" not in bob_run_ids
    assert bob_job_id in bob_run_ids
