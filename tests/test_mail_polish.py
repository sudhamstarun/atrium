"""Tests for Mail Polish: approval execution, full body/Reply-To/web_link, two-way sync,
batched IMAP filing, retroactive rules, manual/update drafts, per-account filing & style."""

from __future__ import annotations

import asyncio
import json
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx

from atrium.core.auth import create_user_token
from atrium.core.db import utc_now_iso
from atrium.core.registry import JobDef
from atrium.core.scheduler import JobContext
from atrium.core.secrets import EnvSecretStore
from atrium.modules.mail.module import add_mail_account
from atrium.modules.mail.providers.base import (
    DraftResult,
    FetchResult,
    FilingAction,
    FilingResult,
    RawMessage,
)
from atrium.modules.mail.providers.imap import ImapMailProvider
from atrium.modules.mail.providers.ms_graph import MsGraphMailProvider
from tests.conftest import AUTH_HEADERS, make_ollama_transport, make_settings, make_sse_bytes


async def test_approval_execution_runs_mail_add_rule_and_push_draft(make_client) -> None:
    """Phase 6: safe_write mail tools (set_rule, compose_draft) execute directly & are audited;
    approval firewall remains active for read_only=False tools without safe_write."""
    composed_drafts: list[dict[str, Any]] = []

    class _Provider:
        async def compose_draft(self, **kwargs) -> dict[str, Any]:
            composed_drafts.append(kwargs)
            return {"draft_ref": "prov-draft-77", "threaded": False}

    client, app = await make_client(mail_provider_factory=lambda _a, _s, _c: _Provider())
    await add_mail_account(
        app.state.db,
        label="gmail",
        provider="imap",
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
    )

    mcp_headers = {
        **AUTH_HEADERS,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    # 1. mail.set_rule executes directly & is audited
    r_add = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "mail.set_rule",
                "arguments": {"match_type": "sender_domain", "pattern": "spammy.example", "category": "noise"},
            },
        },
    )
    add_payload = json.loads(r_add.json()["result"]["content"][0]["text"])
    assert add_payload["rule"]["pattern"] == "spammy.example"
    rules = (await client.get("/v1/mail/rules", headers=AUTH_HEADERS)).json()["rules"]
    assert any(r["pattern"] == "spammy.example" and r["category"] == "noise" for r in rules)

    # 2. mail.compose_draft executes directly & redacts body_text/subject/to in audit_log
    r_draft = await client.post(
        "/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "mail.compose_draft",
                "arguments": {
                    "account": "gmail",
                    "to": "alice@ex.com",
                    "subject": "Confidential plan",
                    "body_text": "Top secret reply body",
                },
            },
        },
    )
    draft_payload = json.loads(r_draft.json()["result"]["content"][0]["text"])
    assert draft_payload["draft_ref"] == "prov-draft-77"
    assert len(composed_drafts) == 1

    audit = (await client.get("/v1/audit?module=mail", headers=AUTH_HEADERS)).json()["entries"]
    draft_audit = [e for e in audit if e["target_id"] == "mail.compose_draft"]
    assert draft_audit
    audit_str = json.dumps(draft_audit[0]["detail"])
    assert "Top secret reply body" not in audit_str
    assert "Confidential plan" not in audit_str
    assert "[redacted]" in audit_str


async def test_imap_newest_first_metadata_batch_filing_and_draft_update() -> None:
    """Verify IMAP initial newest-first fetch, Reply-To/To/Cc/attachments/web_link,
    single-connection batch filing, and draft update without duplicates."""
    msg = EmailMessage()
    msg["From"] = "Support Bot <noreply@vendor.example>"
    msg["Reply-To"] = "Human Support <help@vendor.example>"
    msg["To"] = "me@gmail.com"
    msg["Cc"] = "team@example.com"
    msg["Subject"] = "Ticket #99"
    msg["Date"] = "Wed, 30 Dec 2026 11:00:00 +0000"
    msg["Message-ID"] = "<ticket99@vendor.example>"
    msg.set_content("Full message body with important details far beyond 240 chars. " + ("detail " * 80))
    msg.add_attachment(b"pdf-bytes", maintype="application", subtype="pdf", filename="invoice.pdf")
    raw_bytes = msg.as_bytes()

    fetched_uids: list[str] = []
    fake_imap = MagicMock()
    fake_imap.login.return_value = ("OK", [b"ok"])
    fake_imap.select.return_value = ("OK", [b"5"])
    fake_imap.response.return_value = ("UIDVALIDITY", [b"555"])

    def fake_uid(cmd: str, *args: Any):
        if cmd == "SEARCH":
            return ("OK", [b"1 2 3 4 5"])
        if cmd == "FETCH":
            fetched_uids.append(str(args[0]))
            return ("OK", [(b"1 (BODY[] {100})", raw_bytes)])
        return ("OK", [])

    fake_imap.uid.side_effect = fake_uid
    store = EnvSecretStore(initial={"op://Atrium/Mail - gmail/password": "pw"})
    provider = ImapMailProvider(
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
        secret_store=store,
    )

    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=fake_imap):
        res = await provider.fetch_messages(cursor={}, lookback_days=7, max_messages=2, max_body_chars=1500)

    # Initial sync fetches newest 2 UIDs (4 and 5), not oldest (1 and 2)
    assert fetched_uids == ["4", "5"]
    assert res.messages[0].reply_to == "help@vendor.example"
    assert res.messages[0].to_addresses == "me@gmail.com"
    assert res.messages[0].cc_addresses == "team@example.com"
    assert res.messages[0].has_attachments is True
    assert res.messages[0].attachments[0]["filename"] == "invoice.pdf"
    assert res.messages[0].web_link is not None
    assert "rfc822msgid%3Aticket99%40vendor.example" in res.messages[0].web_link

    # Batched filing uses ONE IMAP4_SSL connection for 3 emails and expunges once
    batch_imap = MagicMock()
    batch_imap.select.return_value = ("OK", [b"3"])
    batch_imap.response.return_value = ("UIDVALIDITY", [b"555"])
    batch_imap.create.return_value = ("OK", [])
    batch_imap.uid.return_value = ("OK", [])
    batch_imap.expunge.return_value = ("OK", [])

    action = FilingAction(
        label="Atrium/Noise",
        folder_name="Atrium - Noise",
        archive_from_inbox=True,
        mark_read=True,
        next_status="filed",
    )
    entries = [
        {"item_id": f"i{k}", "external_id": str(10 + k), "action": action, "expected_uidvalidity": 555}
        for k in range(3)
    ]
    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=batch_imap) as ctor:
        outcomes = await provider.apply_filing_batch(entries=entries)

    assert ctor.call_count == 1
    assert batch_imap.expunge.call_count == 1
    assert all(isinstance(v, FilingResult) and v.status == "filed" for v in outcomes.values())

    # Updating an existing IMAP draft appends new draft and supersedes old UID
    upd_imap = MagicMock()
    upd_imap.append.return_value = ("OK", [b"[APPENDUID 1 99] (Success)"])
    upd_imap.select.return_value = ("OK", [b"1"])
    upd_imap.uid.return_value = ("OK", [])
    upd_imap.expunge.return_value = ("OK", [])
    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=upd_imap):
        d_res = await provider.create_draft(
            external_id="4",
            to_address="help@vendor.example",
            subject="Re: Ticket #99",
            body_text="Updated body",
            existing_draft_id="88",
        )
    assert d_res.provider_draft_id == "99"
    upd_imap.uid.assert_called_with("STORE", "88", "+FLAGS", "(\\Deleted)")
    upd_imap.expunge.assert_called_once()


async def test_graph_removed_delta_to_recipients_draft_update_and_secret_isolation() -> None:
    """Verify Graph @removed capture, non-admin 1Password writeback isolation,
    mid-page final delta advance, and draft PATCH (toRecipients + no duplicates)."""
    store = EnvSecretStore(
        initial={
            "op://Atrium/Microsoft Entra/client_id": "cid",
            "op://Atrium/Mail - alice - outlook/msal_cache": "orig-alice-cache",
            "op://Atrium/Mail - outlook/msal_cache": "admin-cache-untouched",
        }
    )
    fake_cache = MagicMock()
    fake_cache.has_state_changed = True
    fake_cache.serialize.return_value = "refreshed-alice-cache"
    fake_app = MagicMock()
    fake_app.get_accounts.return_value = [{"username": "alice@outlook.com"}]
    fake_app.acquire_token_silent.return_value = {"access_token": "tok"}

    seen_reqs: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen_reqs.append((request.method, request.url.path, body))
        if request.method == "GET" and "/messages/delta" in request.url.path:
            # 2 items > max_messages=1 on a final page (no @odata.nextLink), plus @removed
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "m1",
                            "subject": "Msg 1",
                            "from": {"emailAddress": {"address": "a@ex.com"}},
                            "replyTo": [{"emailAddress": {"address": "reply@ex.com"}}],
                            "webLink": "https://outlook.live.com/mail/0/id/m1",
                            "hasAttachments": True,
                            "body": {"contentType": "text", "content": "Hello 1"},
                        },
                        {
                            "id": "m2",
                            "subject": "Msg 2",
                            "from": {"emailAddress": {"address": "b@ex.com"}},
                            "body": {"contentType": "text", "content": "Hello 2"},
                        },
                        {
                            "id": "m-old-archived",
                            "@removed": {"reason": "deleted"},
                        },
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=next",
                },
            )
        return httpx.Response(200, json={"id": "existing-draft-1"})

    provider = MsGraphMailProvider(
        label="outlook",
        email_address="alice@outlook.com",
        secret_ref="op://Atrium/Mail - alice - outlook/msal_cache",
        client_id_ref="op://Atrium/Microsoft Entra/client_id",
        secret_store=store,
        graph_scope_mode="read_write",
        transport=httpx.MockTransport(handler),
    )

    with (
        patch("atrium.modules.mail.providers.ms_graph.msal.SerializableTokenCache", return_value=fake_cache),
        patch("atrium.modules.mail.providers.ms_graph.msal.PublicClientApplication", return_value=fake_app),
    ):
        res = await provider.fetch_messages(cursor={}, lookback_days=7, max_messages=1, max_body_chars=500)
        # Alice's cache updated; admin's cache untouched!
        assert await store.get("op://Atrium/Mail - alice - outlook/msal_cache") == "refreshed-alice-cache"
        assert await store.get("op://Atrium/Mail - outlook/msal_cache") == "admin-cache-untouched"
        # Final page advanced delta_link cleanly and captured @removed + webLink + replyTo
        assert len(res.messages) == 2
        assert res.messages[0].reply_to == "reply@ex.com"
        assert res.messages[0].web_link == "https://outlook.live.com/mail/0/id/m1"
        assert res.messages[0].has_attachments is True
        assert res.removed_external_ids == ["m-old-archived"]
        assert "$deltatoken=next" in res.cursor["delta_link"]

        # Updating existing draft patches directly (no duplicate createReply) and applies toRecipients
        d_res = await provider.create_draft(
            external_id="m1",
            to_address="override@ex.com",
            subject="Re: Msg 1",
            body_text="Edited reply",
            existing_draft_id="existing-draft-1",
        )
        assert d_res.provider_draft_id == "existing-draft-1"

    patch_calls = [r for r in seen_reqs if r[0] == "PATCH" and r[1].endswith("/existing-draft-1")]
    assert len(patch_calls) == 1
    assert patch_calls[0][2]["toRecipients"] == [{"emailAddress": {"address": "override@ex.com"}}]
    assert not any(r[1].endswith("/createReply") for r in seen_reqs)


async def test_retroactive_rules_vip_enrichment_draft_body_backfill_and_accounts_api(make_client, tmp_path: Path) -> None:
    """End-to-end test for full-body drafting, retroactive rules, rule PATCH, VIP enrichment,
    per-account filing_mode + backfill, sort/pagination, archive-on-dismiss, style guide & accounts REST."""
    store = EnvSecretStore(initial={"op://Atrium/Atrium API/token": "atr_test_secret_token_12345"})

    filed_ids: list[str] = []

    class _Provider:
        async def fetch_messages(self, **_kwargs) -> FetchResult:
            return FetchResult(
                messages=[
                    RawMessage(
                        external_id="u1",
                        sender="VIP Boss <boss@corp.example>",
                        sender_email="boss@corp.example",
                        sender_domain="corp.example",
                        reply_to="boss-direct@corp.example",
                        subject="Q1 Plan",
                        body_text=("Intro " * 50) + "CRITICAL_DETAIL_AT_END: Confirm budget by 5pm Friday.",
                        received_at="2026-12-30T11:00:00Z",
                        snippet="Intro " * 30,
                        uidvalidity=100,
                    ),
                    RawMessage(
                        external_id="u2",
                        sender="Promo <deals@shop.example>",
                        sender_email="deals@shop.example",
                        sender_domain="shop.example",
                        subject="Big Sale",
                        body_text="Buy everything now!",
                        received_at="2026-12-30T12:00:00Z",
                        snippet="Buy everything now!",
                        uidvalidity=100,
                    ),
                ],
                cursor={"uidvalidity": 100, "last_uid": 2},
                removed_external_ids=["u-old-removed"],
            )

        async def apply_filing(self, *, external_id, action, **_kwargs) -> FilingResult:
            filed_ids.append(external_id)
            return FilingResult(status=action.next_status)

    captured_prompts: list[str] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        user_msg = payload["messages"][-1]["content"]
        captured_prompts.append(user_msg)
        if "Draft a plain-text reply" in user_msg:
            content = "Confirmed — budget will be sent before 5pm Friday."
        else:
            content = json.dumps(
                {
                    "category": "paper_trail",
                    "confidence": 0.95,
                    "urgency": 4,
                    "summary": "Confirm Q1 budget by 5pm Friday",
                    "action_hint": "Send budget sign-off",
                }
            )
        return httpx.Response(
            200,
            content=make_sse_bytes([{"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": "stop"}]}]),
            headers={"content-type": "text/event-stream"},
        )

    client, app = await make_client(
        settings=make_settings(tmp_path, mail_filing_mode="shadow"),
        secret_store=store,
        mail_provider_factory=lambda _a, _s, _c: _Provider(),
        transport=make_ollama_transport(chat_handler=chat_handler),
    )

    # 1. Add Gmail account via REST API
    add_acct = await client.post(
        "/v1/mail/accounts/gmail",
        headers=AUTH_HEADERS,
        json={
            "label": "gmail",
            "email_address": "me@gmail.com",
            "app_password": "secret-app-password",
        },
    )
    assert add_acct.status_code == 201
    acct_id = add_acct.json()["account"]["id"]
    assert await store.get("op://Atrium/Mail - gmail/password") == "secret-app-password"

    # Seed an old item that will be auto-dismissed via removed_external_ids
    await app.state.db.execute(
        "INSERT INTO mail_items (id, account_id, external_id, sender, subject, snippet, category, confidence, urgency, summary, dismissed, triaged_at) "
        "VALUES ('old-item', ?, 'u-old-removed', 'x@y.com', 'Old', 'Old', 'noise', 0.9, 1, 'Old', 0, ?)",
        (acct_id, utc_now_iso()),
    )

    # Create a VIP needs_attention rule BEFORE sync
    vip_rule = (
        await client.post(
            "/v1/mail/rules",
            headers=AUTH_HEADERS,
            json={"match_type": "sender_email", "pattern": "boss@corp.example", "category": "needs_attention"},
        )
    ).json()["rule"]

    # Sync
    sync_resp = await client.post("/v1/mail/sync", headers=AUTH_HEADERS)
    job_id = sync_resp.json()["job_id"]
    for _ in range(50):
        run = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if run["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)
    assert run["status"] == "succeeded"
    assert run["result"]["results"][0]["removed_synced"] == 1

    # Old removed item was auto-dismissed
    old_item = (await client.get("/v1/mail/items/old-item", headers=AUTH_HEADERS)).json()["item"]
    assert old_item["dismissed"] is True

    # VIP rule locked category=needs_attention while enriching summary/action_hint from LLM!
    items_newest = (
        await client.get("/v1/mail/items?sort=newest&limit=1&offset=0", headers=AUTH_HEADERS)
    ).json()
    assert items_newest["total"] == 2
    assert items_newest["has_more"] is True
    assert items_newest["items"][0]["subject"] == "Big Sale"  # 12:00 > 11:00

    all_items = {
        i["subject"]: i
        for i in (await client.get("/v1/mail/items", headers=AUTH_HEADERS)).json()["items"]
    }
    vip_item = all_items["Q1 Plan"]
    assert vip_item["category"] == "needs_attention"
    assert vip_item["confidence"] == 1.0
    assert vip_item["rule_id"] == vip_rule["id"]
    assert vip_item["summary"] == "Confirm Q1 budget by 5pm Friday"
    assert vip_item["action_hint"] == "Send budget sign-off"
    assert "CRITICAL_DETAIL_AT_END" in vip_item["body_text"]

    # Per-user style guide PUT + GET + draft generation uses FULL body_text & Reply-To!
    style_put = await client.put(
        "/v1/mail/style",
        headers=AUTH_HEADERS,
        json={"style_md": "Be ultra concise. Sign off: Best, T."},
    )
    assert style_put.status_code == 200
    assert (await client.get("/v1/mail/style", headers=AUTH_HEADERS)).json()["style_md"] == "Be ultra concise. Sign off: Best, T."

    draft_gen = await client.post(
        f"/v1/mail/items/{vip_item['id']}/draft",
        headers=AUTH_HEADERS,
        json={"instructions": "Confirm Friday"},
    )
    assert draft_gen.status_code == 201
    draft = draft_gen.json()["draft"]
    assert draft["to_address"] == "boss-direct@corp.example"  # Used Reply-To!
    assert any("CRITICAL_DETAIL_AT_END" in p for p in captured_prompts)

    # Delete draft
    del_draft = await client.delete(f"/v1/mail/drafts/{draft['id']}", headers=AUTH_HEADERS)
    assert del_draft.status_code == 200 and del_draft.json()["deleted"] is True

    # Retroactive rule creation moves existing "Big Sale" from paper_trail -> noise!
    promo_item = all_items["Big Sale"]
    assert promo_item["category"] == "paper_trail"
    rule_retro = await client.post(
        "/v1/mail/rules",
        headers=AUTH_HEADERS,
        json={
            "match_type": "sender_domain",
            "pattern": "shop.example",
            "category": "noise",
            "apply_retroactively": True,
        },
    )
    assert rule_retro.status_code == 201
    assert rule_retro.json()["retroactive_count"] == 1
    promo_after = (await client.get(f"/v1/mail/items/{promo_item['id']}", headers=AUTH_HEADERS)).json()["item"]
    assert promo_after["category"] == "noise"

    # PATCH rule: pause + change category
    patch_r = await client.patch(
        f"/v1/mail/rules/{rule_retro.json()['rule']['id']}",
        headers=AUTH_HEADERS,
        json={"enabled": False, "category": "reading"},
    )
    assert patch_r.status_code == 200
    assert patch_r.json()["rule"]["enabled"] is False
    assert patch_r.json()["rule"]["category"] == "reading"

    # Per-account filing_mode override -> auto_file + backfill files existing pending/shadow items!
    upd_acct = await client.patch(
        f"/v1/mail/accounts/{acct_id}",
        headers=AUTH_HEADERS,
        json={"filing_mode": "auto_file"},
    )
    assert upd_acct.status_code == 200
    assert upd_acct.json()["account"]["effective_filing_mode"] == "auto_file"

    bf_resp = await client.post("/v1/mail/filing/backfill", headers=AUTH_HEADERS, json={})
    assert bf_resp.status_code == 200
    assert bf_resp.json()["filed"] + bf_resp.json()["labeled"] >= 2
    assert "u1" in filed_ids and "u2" in filed_ids

    # Dismiss with archive_external=True
    dis_ext = await client.post(
        f"/v1/mail/items/{vip_item['id']}/dismiss",
        headers=AUTH_HEADERS,
        json={"archive_external": True},
    )
    assert dis_ext.status_code == 200
    assert dis_ext.json()["archive"]["status"] == "filed"

    # Re-triage item
    retriage = await client.post(f"/v1/mail/items/{promo_item['id']}/retriage", headers=AUTH_HEADERS)
    assert retriage.status_code == 200
    assert retriage.json()["item"]["category"] == "paper_trail"

    # Delete account via REST
    rm_acct = await client.delete(f"/v1/mail/accounts/{acct_id}", headers=AUTH_HEADERS)
    assert rm_acct.status_code == 200 and rm_acct.json()["deleted"] is True


async def test_scheduler_allows_concurrent_per_user_sync_without_conflict(make_client) -> None:
    """User A syncing mail.triage must not block User B with 409 Conflict."""
    _client, app = await make_client()
    now = utc_now_iso()
    await app.state.db.execute(
        "INSERT INTO users (id, slug, email, display_name, role, active, created_at) VALUES ('usr_alice', 'alice', 'alice@ex.com', 'Alice', 'member', 1, ?)",
        (now,),
    )
    await app.state.db.execute(
        "INSERT INTO users (id, slug, email, display_name, role, active, created_at) VALUES ('usr_bob', 'bob', 'bob@ex.com', 'Bob', 'member', 1, ?)",
        (now,),
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_job(ctx: JobContext) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"user_id": ctx.payload.get("user_id")}

    jd = JobDef(module="mail", name="triage_test", handler=slow_job)
    j_alice = await app.state.scheduler.enqueue_job(jd, payload={"user_id": "usr_alice"}, user_id="usr_alice")
    await started.wait()

    # Bob can run concurrently while Alice is in-flight!
    j_bob = await app.state.scheduler.enqueue_job(jd, payload={"user_id": "usr_bob"}, user_id="usr_bob")
    assert j_bob != j_alice

    # Duplicate for Alice still raises JobAlreadyRunningError
    from atrium.core.scheduler import JobAlreadyRunningError

    try:
        await app.state.scheduler.enqueue_job(jd, payload={"user_id": "usr_alice"}, user_id="usr_alice")
        raise AssertionError("Expected JobAlreadyRunningError for duplicate user flight")
    except JobAlreadyRunningError:
        pass

    release.set()
    for _ in range(50):
        ra = await app.state.scheduler.get_job_run(j_alice)
        rb = await app.state.scheduler.get_job_run(j_bob)
        if ra and rb and ra["status"] == "succeeded" and rb["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)
    assert ra["status"] == "succeeded" and rb["status"] == "succeeded"
