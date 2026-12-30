"""Tests for Phase 4 migration 003, deterministic mail rules, noisy senders, and MCP firewall."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from atrium.core.db import Database
from atrium.core.secrets import EnvSecretStore
from atrium.modules.mail.module import add_mail_account
from atrium.modules.mail.providers.base import FetchResult, RawMessage
from atrium.modules.mail.rules import match_rule, upsert_rule
from tests.conftest import AUTH_HEADERS, make_ollama_transport, make_sse_bytes


async def test_migration_003_remaps_legacy_categories_and_backfills_senders(tmp_path: Path) -> None:
    migrations_dir = Path(__file__).resolve().parent.parent / "atrium" / "core" / "migrations"
    subset_dir = tmp_path / "migrations_v2"
    subset_dir.mkdir()
    for name in ("001_initial.sql", "002_mail.sql"):
        (subset_dir / name).write_text((migrations_dir / name).read_text(encoding="utf-8"), encoding="utf-8")

    db_path = tmp_path / "legacy.db"
    db = Database(db_path, migrations_dir=subset_dir)
    await db.connect()
    await db.execute(
        "INSERT INTO mail_accounts (id, label, provider, email_address, config_json, secret_ref, enabled, cursor_json, created_at) "
        "VALUES ('a1', 'gmail', 'imap', 'me@gmail.com', '{}', 'op://Atrium/Mail - gmail/password', 1, '{}', '2026-12-01T00:00:00Z')"
    )
    legacy_rows = [
        ("m1", "e1", "Boss <Boss@Corp.Example>", "urgent"),
        ("m2", "e2", "alice@example.org", "action_needed"),
        ("m3", "e3", "mystery@example.net", "uncategorized"),
        ("m4", "e4", "Bank <Alerts@Bank.Example>", "finance"),
        ("m5", "e5", "Courier <ship@carrier.example>", "deliveries"),
        ("m6", "e6", "Writer <news@substack.example>", "subscriptions"),
        ("m7", "e7", "Promo <deals@shop.example>", "noise"),
    ]
    for mid, ext, sender, cat in legacy_rows:
        await db.execute(
            "INSERT INTO mail_items (id, account_id, external_id, sender, subject, snippet, category, urgency, summary, dismissed, triaged_at) "
            "VALUES (?, 'a1', ?, ?, 'subj', '', ?, 2, 'sum', 0, '2026-12-01T00:00:00Z')",
            (mid, ext, sender, cat),
        )
    await db.close()

    # Now apply full migrations including 003_mail_attention_and_rules.sql
    db_v3 = Database(db_path, migrations_dir=migrations_dir)
    await db_v3.connect()
    try:
        rows = {r["id"]: r for r in await db_v3.fetchall("SELECT * FROM mail_items")}
        assert rows["m1"]["category"] == "needs_attention"
        assert rows["m1"]["sender_email"] == "boss@corp.example"
        assert rows["m1"]["sender_domain"] == "corp.example"
        assert rows["m2"]["category"] == "needs_attention"
        assert rows["m2"]["sender_email"] == "alice@example.org"
        assert rows["m2"]["sender_domain"] == "example.org"
        assert rows["m3"]["category"] == "needs_attention"
        assert rows["m4"]["category"] == "paper_trail"
        assert rows["m4"]["sender_email"] == "alerts@bank.example"
        assert rows["m5"]["category"] == "paper_trail"
        assert rows["m6"]["category"] == "reading"
        assert rows["m7"]["category"] == "noise"

        # Verify mail_rules and mail_drafts tables exist
        tables = {
            r["name"]
            for r in await db_v3.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "mail_rules" in tables
        assert "mail_drafts" in tables
    finally:
        await db_v3.close()


async def test_rule_precedence_and_hit_count(tmp_path: Path) -> None:
    db = Database(tmp_path / "rules.db")
    await db.connect()
    try:
        r_subj = await upsert_rule(
            db, match_type="subject_contains", pattern="invoice", category="paper_trail"
        )
        r_dom = await upsert_rule(
            db, match_type="sender_domain", pattern="acme.example", category="noise"
        )
        r_email = await upsert_rule(
            db, match_type="sender_email", pattern="vip@acme.example", category="needs_attention"
        )

        # sender_email beats sender_domain and subject_contains
        m1 = await match_rule(
            db,
            sender_email="vip@acme.example",
            sender_domain="acme.example",
            subject="Your Invoice #1",
        )
        assert m1 is not None and m1["id"] == r_email["id"] and m1["hit_count"] == 1

        # sender_domain beats subject_contains (including subdomain)
        m2 = await match_rule(
            db,
            sender_email="promo@mail.acme.example",
            sender_domain="mail.acme.example",
            subject="Invoice promo",
        )
        assert m2 is not None and m2["id"] == r_dom["id"] and m2["hit_count"] == 1

        # subject_contains matches when sender rules don't
        m3 = await match_rule(
            db,
            sender_email="billing@other.example",
            sender_domain="other.example",
            subject="Monthly INVOICE attached",
        )
        assert m3 is not None and m3["id"] == r_subj["id"] and m3["hit_count"] == 1
    finally:
        await db.close()


async def test_rule_bypasses_llm_with_zero_calls(make_client) -> None:
    store = EnvSecretStore(
        initial={
            "op://Atrium/Atrium API/token": "atr_test_secret_token_12345",
            "op://Atrium/Mail - gmail/password": "pw",
        }
    )

    class _FixtureProvider:
        async def fetch_messages(self, **_kwargs) -> FetchResult:
            return FetchResult(
                messages=[
                    RawMessage(
                        external_id="r1",
                        sender="Promo <deals@spam.example>",
                        sender_email="deals@spam.example",
                        sender_domain="spam.example",
                        is_bulk=True,
                        unsubscribe_url="https://spam.example/unsub",
                        subject="50% off everything",
                        body_text="Buy now",
                        received_at="2026-12-30T10:00:00Z",
                        snippet="Buy now",
                    ),
                    RawMessage(
                        external_id="r2",
                        sender="Friend <friend@example.org>",
                        sender_email="friend@example.org",
                        sender_domain="example.org",
                        subject="Dinner Friday?",
                        body_text="Want to grab dinner?",
                        received_at="2026-12-30T10:05:00Z",
                        snippet="Want to grab dinner?",
                    ),
                ],
                cursor={"last_uid": 2},
            )

    llm_calls = 0

    def chat_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        content = json.dumps(
            {
                "category": "needs_attention",
                "confidence": 0.95,
                "urgency": 3,
                "summary": "Dinner invite",
                "action_hint": "Reply yes/no",
            }
        )
        return httpx.Response(
            200,
            content=make_sse_bytes([{"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}]}]),
            headers={"content-type": "text/event-stream"},
        )

    client, app = await make_client(
        secret_store=store,
        mail_provider_factory=lambda _a, _s, _c: _FixtureProvider(),
        transport=make_ollama_transport(chat_handler=chat_handler),
    )

    await add_mail_account(
        app.state.db,
        label="gmail",
        provider="imap",
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
    )
    created_rule = (
        await client.post(
            "/v1/mail/rules",
            headers=AUTH_HEADERS,
            json={"match_type": "sender_domain", "pattern": "spam.example", "category": "noise"},
        )
    ).json()["rule"]

    sync_resp = await client.post("/v1/mail/sync", headers=AUTH_HEADERS)
    assert sync_resp.status_code == 202
    job_id = sync_resp.json()["job_id"]
    for _ in range(50):
        run = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if run["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)

    assert run["status"] == "succeeded"
    assert run["result"]["results"][0]["rule_hits"] == 1
    assert llm_calls == 1  # Strictly skipped for rule-matched message

    items = {i["external_id"]: i for i in (await client.get("/v1/mail/items", headers=AUTH_HEADERS)).json()["items"]}
    assert items["r1"]["model_used"] == "rule"
    assert items["r1"]["confidence"] == 1.0
    assert items["r1"]["rule_id"] == created_rule["id"]
    assert items["r1"]["category"] == "noise"
    assert items["r2"]["model_used"] == "gemma4:e4b"

    # Noisy senders endpoint returns https unsubscribe URL & has_rule=True
    senders = (await client.get("/v1/mail/senders?category=noise", headers=AUTH_HEADERS)).json()["senders"]
    assert len(senders) == 1
    assert senders[0]["sender_email"] == "deals@spam.example"
    assert senders[0]["unsubscribe_url"] == "https://spam.example/unsub"
    assert senders[0]["has_rule"] is True

    # Delete rule
    del_resp = await client.delete(f"/v1/mail/rules/{created_rule['id']}", headers=AUTH_HEADERS)
    assert del_resp.status_code == 200 and del_resp.json()["deleted"] is True
    assert (await client.get("/v1/mail/rules", headers=AUTH_HEADERS)).json()["rules"] == []


async def test_apply_to_sender_and_mcp_approval_firewall(make_client) -> None:
    store = EnvSecretStore(
        initial={
            "op://Atrium/Atrium API/token": "atr_test_secret_token_12345",
            "op://Atrium/Mail - gmail/password": "pw",
        }
    )

    class _FixtureProvider:
        async def fetch_messages(self, **_kwargs) -> FetchResult:
            return FetchResult(
                messages=[
                    RawMessage(
                        external_id="m1",
                        sender="Updates <news@blog.example>",
                        sender_email="news@blog.example",
                        sender_domain="blog.example",
                        subject="Weekly post",
                        body_text="Hello reader",
                        received_at="2026-12-30T09:00:00Z",
                        snippet="Hello reader",
                    )
                ],
                cursor={"last_uid": 1},
            )

    def chat_handler(_request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "category": "noise",
                "confidence": 0.9,
                "urgency": 1,
                "summary": "Blog update",
                "action_hint": None,
            }
        )
        return httpx.Response(
            200,
            content=make_sse_bytes([{"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}]}]),
            headers={"content-type": "text/event-stream"},
        )

    client, app = await make_client(
        secret_store=store,
        mail_provider_factory=lambda _a, _s, _c: _FixtureProvider(),
        transport=make_ollama_transport(chat_handler=chat_handler),
    )

    await add_mail_account(
        app.state.db,
        label="gmail",
        provider="imap",
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
    )
    sync_resp = await client.post("/v1/mail/sync", headers=AUTH_HEADERS)
    job_id = sync_resp.json()["job_id"]
    for _ in range(50):
        run = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if run["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)

    item_id = (await client.get("/v1/mail/items", headers=AUTH_HEADERS)).json()["items"][0]["id"]

    # apply_to_sender=True creates a sender_email rule in mail_rules
    recat = await client.post(
        f"/v1/mail/items/{item_id}/category",
        headers=AUTH_HEADERS,
        json={"category": "reading", "apply_to_sender": True},
    )
    assert recat.status_code == 200
    assert recat.json()["item"]["category"] == "reading"
    assert recat.json()["rule"]["pattern"] == "news@blog.example"
    assert recat.json()["rule"]["category"] == "reading"

    mcp_headers = {
        **AUTH_HEADERS,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    # Read-only MCP tools execute immediately
    r_list = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mail.list_rules", "arguments": {}}},
    )
    assert r_list.status_code == 200
    assert len(json.loads(r_list.json()["result"]["content"][0]["text"])["rules"]) == 1

    r_senders = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mail.list_noisy_senders", "arguments": {"category": "reading"}}},
    )
    assert r_senders.status_code == 200
    assert json.loads(r_senders.json()["result"]["content"][0]["text"])["senders"][0]["sender_email"] == "news@blog.example"

    r_draft = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mail.draft_reply", "arguments": {"item_id": item_id, "instructions": "Say thanks"}}},
    )
    assert r_draft.status_code == 200
    draft_payload = json.loads(r_draft.json()["result"]["content"][0]["text"])
    assert draft_payload["status"] == "local_only"
    draft_id = draft_payload["draft"]["id"]

    # Write MCP tools (mail.add_rule & mail.push_draft) are intercepted by the Approval Firewall
    r_add = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "mail.add_rule",
                "arguments": {"match_type": "sender_domain", "pattern": "blocked.example", "category": "noise"},
            },
        },
    )
    add_res = json.loads(r_add.json()["result"]["content"][0]["text"])
    assert add_res["status"] == "pending_approval"

    r_push = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "mail.push_draft", "arguments": {"draft_id": draft_id}}},
    )
    push_res = json.loads(r_push.json()["result"]["content"][0]["text"])
    assert push_res["status"] == "pending_approval"

    # Rule was NOT actually inserted
    rules_after = (await client.get("/v1/mail/rules", headers=AUTH_HEADERS)).json()["rules"]
    assert all(r["pattern"] != "blocked.example" for r in rules_after)

    approvals = (await client.get("/v1/approvals?status=pending", headers=AUTH_HEADERS)).json()["approvals"]
    actions = {a["action"] for a in approvals}
    assert "mail.add_rule" in actions
    assert "mail.push_draft" in actions
