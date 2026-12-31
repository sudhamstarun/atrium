"""Regression tests for mail.backfill_sweep, SafeBulkSenderCache, Graph 410 reset, synonyms & feedback guards."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import httpx

from atrium.core.db import Database, utc_now_iso
from atrium.core.secrets import EnvSecretStore
from atrium.modules.mail.backfill import SafeBulkSenderCache
from atrium.modules.mail.filing import sync_folder_feedback
from atrium.modules.mail.module import add_mail_account
from atrium.modules.mail.providers.base import FilingResult, FolderFeedbackMove, RawMessage
from atrium.modules.mail.providers.ms_graph import MsGraphMailProvider
from atrium.modules.mail.triage import TriageResult, parse_triage_json
from tests.conftest import AUTH_HEADERS, make_ollama_transport, make_settings


def test_safe_bulk_sender_cache_rules_and_two_hit_confirmation() -> None:
    cache = SafeBulkSenderCache()
    noise_res = TriageResult(category="noise", confidence=0.96, urgency=1, needs_reply=False, summary="Sale")
    otp_res = TriageResult(category="security_otp", confidence=0.99, urgency=3, needs_reply=False, summary="Code")
    fin_res = TriageResult(category="finance", confidence=0.99, urgency=2, needs_reply=False, summary="Bill")

    # Personal webmail domain NEVER cached
    assert (
        cache.observe(
            account_id="a1",
            sender_email="alice@gmail.com",
            sender_domain="gmail.com",
            is_bulk=True,
            is_known_contact=False,
            is_reply_to_me=False,
            result=noise_res,
        )
        is False
    )

    # security_otp & finance NEVER cached
    for bad_res in (otp_res, fin_res):
        assert (
            cache.observe(
                account_id="a1",
                sender_email="alerts@bank.example",
                sender_domain="bank.example",
                is_bulk=True,
                is_known_contact=False,
                is_reply_to_me=False,
                result=bad_res,
            )
            is False
        )

    # 2-hit confirmation required before lookup activates
    assert (
        cache.observe(
            account_id="a1",
            sender_email="promo@shop.example",
            sender_domain="shop.example",
            is_bulk=True,
            is_known_contact=False,
            is_reply_to_me=False,
            result=noise_res,
        )
        is False
    )
    assert (
        cache.lookup(
            account_id="a1",
            sender_email="promo@shop.example",
            sender_domain="shop.example",
            subject="50% off shoes",
            is_bulk=True,
            has_attachments=False,
            is_known_contact=False,
            is_reply_to_me=False,
        )
        is None
    )
    assert (
        cache.observe(
            account_id="a1",
            sender_email="promo@shop.example",
            sender_domain="shop.example",
            is_bulk=True,
            is_known_contact=False,
            is_reply_to_me=False,
            result=noise_res,
        )
        is True
    )
    # Normal promo hits cache
    hit = cache.lookup(
        account_id="a1",
        sender_email="promo@shop.example",
        sender_domain="shop.example",
        subject="Weekend flash sale",
        is_bulk=True,
        has_attachments=False,
        is_known_contact=False,
        is_reply_to_me=False,
    )
    assert hit is not None and hit.category == "noise"

    # High-stakes subject or attachment bypasses cache
    assert (
        cache.lookup(
            account_id="a1",
            sender_email="promo@shop.example",
            sender_domain="shop.example",
            subject="Password reset verification required",
            is_bulk=True,
            has_attachments=False,
            is_known_contact=False,
            is_reply_to_me=False,
        )
        is None
    )
    assert (
        cache.lookup(
            account_id="a1",
            sender_email="promo@shop.example",
            sender_domain="shop.example",
            subject="Weekend flash sale",
            is_bulk=True,
            has_attachments=True,
            is_known_contact=False,
            is_reply_to_me=False,
        )
        is None
    )


def test_parse_triage_json_synonyms_and_safe_security_fallback() -> None:
    sub = parse_triage_json('{"category":"subscriptions","confidence":0.95,"urgency":1,"summary":"Digest"}', "Digest")
    assert sub.category == "reading"

    mixed = parse_triage_json('{"category":"Needs-Attention","confidence":0.95,"urgency":4,"summary":"Hi"}', "Hi")
    assert mixed.category == "needs_attention"

    # Ambiguous "security" MUST NOT map to security_otp; fails safely to needs_attention
    sec = parse_triage_json('{"category":"security","confidence":0.95,"urgency":4,"summary":"Alert"}', "Alert")
    assert sec.category == "needs_attention"


async def test_sync_folder_feedback_ignores_unfiled_and_same_label(tmp_path) -> None:
    settings = make_settings(tmp_path, mail_filing_mode="auto_file", mail_auto_learn_moves=True)
    db = Database(settings.db_path)
    await db.connect()
    try:
        acct = await add_mail_account(
            db,
            label="gmail",
            provider="imap",
            email_address="me@gmail.com",
            secret_ref="op://Atrium/Mail - gmail/password",
            filing_mode="auto_file",
        )
        now = utc_now_iso()
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, internet_msg_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, filed_label, triaged_at) "
            "VALUES ('u1', 'usr_admin', ?, '1', '<u1@ex.com>', 'Spam <spam@shop.example>', 'spam@shop.example', 'shop.example', 'Sale', 'Sale', 'noise', 0.9, 1, 'Sale', 0, NULL, ?)",
            (acct["id"], now),
        )
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, internet_msg_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, filed_label, triaged_at) "
            "VALUES ('u2', 'usr_admin', ?, '2', '<u2@ex.com>', 'Promo <promo@shop.example>', 'promo@shop.example', 'shop.example', 'Deal', 'Deal', 'noise', 0.9, 1, 'Deal', 0, 'Atrium/Attention', ?)",
            (acct["id"], now),
        )

        class _FB:
            async def scan_folder_feedback(self, **_kwargs):
                return [
                    FolderFeedbackMove(item_id="u1", new_category="needs_attention", new_label="Atrium/Attention"),
                    FolderFeedbackMove(item_id="u2", new_category="needs_attention", new_label="Atrium/Attention"),
                ]

        learned = await sync_folder_feedback(db, account=acct, provider=_FB(), settings=settings)
        assert learned == []
        rules = await db.fetchall("SELECT * FROM mail_rules")
        assert rules == []
    finally:
        await db.close()


async def test_graph_410_resets_expired_next_link_cleanly() -> None:
    store = EnvSecretStore(
        initial={
            "op://Atrium/Microsoft Entra/client_id": "client-123",
            "op://Atrium/Mail - outlook/msal_cache": "cache",
        }
    )
    fake_cache = MagicMock()
    fake_cache.has_state_changed = False
    fake_app = MagicMock()
    fake_app.get_accounts.return_value = [{"username": "me@outlook.com"}]
    fake_app.acquire_token_silent.return_value = {"access_token": "tok"}

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "expired-next-link" in url:
            return httpx.Response(410, json={"error": {"code": "SyncStateNotFound"}})
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "m1",
                        "subject": "Fresh",
                        "from": {"emailAddress": {"address": "a@b.com"}},
                        "receivedDateTime": "2026-12-30T10:00:00Z",
                        "body": {"contentType": "text", "content": "Hello"},
                    }
                ],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$skiptoken=fresh2",
            },
        )

    prov = MsGraphMailProvider(
        label="outlook",
        email_address="me@outlook.com",
        secret_ref="op://Atrium/Mail - outlook/msal_cache",
        client_id_ref="op://Atrium/Microsoft Entra/client_id",
        secret_store=store,
        transport=httpx.MockTransport(handler),
    )
    with (
        patch("atrium.modules.mail.providers.ms_graph.msal.SerializableTokenCache", return_value=fake_cache),
        patch("atrium.modules.mail.providers.ms_graph.msal.PublicClientApplication", return_value=fake_app),
    ):
        res = await prov.fetch_messages(
            cursor={"next_link": "https://graph.microsoft.com/v1.0/expired-next-link"},
            lookback_days=7,
            max_messages=1,
            max_body_chars=500,
        )

    assert len(res.messages) == 1
    assert "expired-next-link" not in (res.cursor.get("next_link") or "")
    assert "fresh2" in (res.cursor.get("next_link") or "")


async def test_mail_backfill_sweep_job_end_to_end_and_cursor_isolation(make_client, tmp_path) -> None:
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    filed_ids: list[str] = []

    class _ImapBackfillProvider:
        async def list_inbox_uids_since(self, since: datetime) -> list[str]:
            return ["30", "20", "10", "5"]

        async def fetch_inbox_messages_by_uids(self, uids: list[str], max_body_chars: int = 1500) -> list[RawMessage]:
            by_uid = {
                "30": RawMessage(external_id="30", sender="OTP <otp@bank.com>", subject="Code 1234", body_text="Code", received_at=fresh_ts, uidvalidity=99),
                "20": RawMessage(external_id="20", sender="News <noreply@shop.example>", sender_email="noreply@shop.example", sender_domain="shop.example", subject="Deal 1", body_text="Sale", received_at=old_ts, is_bulk=True, uidvalidity=99),
                "10": RawMessage(external_id="10", sender="News <noreply@shop.example>", sender_email="noreply@shop.example", sender_domain="shop.example", subject="Deal 2", body_text="Sale", received_at=old_ts, is_bulk=True, uidvalidity=99),
                "5": RawMessage(external_id="5", sender="News <noreply@shop.example>", sender_email="noreply@shop.example", sender_domain="shop.example", subject="Deal 3", body_text="Sale", received_at=old_ts, is_bulk=True, uidvalidity=99),
            }
            return [by_uid[u] for u in uids if u in by_uid]

        async def apply_filing_batch(self, entries: list[dict[str, Any]]):
            out = {}
            for e in entries:
                filed_ids.append(e["external_id"])
                out[e["item_id"]] = FilingResult(status=e["action"].next_status)
            return out

    llm_calls = 0

    def chat_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        return httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": json.dumps({"category": "noise", "confidence": 0.96, "urgency": 1, "needs_reply": False, "summary": "Promo"}),
                },
                "done": True,
            },
        )

    settings = make_settings(tmp_path, mail_filing_mode="auto_file")
    client, app = await make_client(
        settings=settings,
        transport=make_ollama_transport(chat_handler=chat_handler),
        mail_provider_factory=lambda _a, _s, _c: _ImapBackfillProvider(),
    )
    acct = await add_mail_account(
        app.state.db,
        label="gmail",
        provider="imap",
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
        filing_mode="auto_file",
    )
    original_cursor = '{"folder": "INBOX", "uidvalidity": 99, "last_uid": 30}'
    await app.state.db.execute("UPDATE mail_accounts SET cursor_json = ? WHERE id = ?", (original_cursor, acct["id"]))

    resp = await client.post(
        "/v1/jobs/mail.backfill_sweep/run",
        headers=AUTH_HEADERS,
        json={"payload": {"lookback_days": 180, "batch_size": 10, "use_bulk_cache": True}},
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    for _ in range(80):
        run = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if run["status"] in ("succeeded", "failed", "cancelled"):
            break
        await asyncio.sleep(0.02)

    assert run["status"] == "succeeded"
    res = run["result"]
    assert res["total"] == 4
    assert res["processed"] == 4
    assert res["filed"] == 3  # 20, 10, 5 filed; 30 skipped as fresh (<15m)
    assert res["cache_hits"] == 1  # 2 LLM hits confirm, 3rd hits backfill_cache
    assert llm_calls == 2
    assert "30" not in filed_ids

    # Cursor MUST remain untouched
    acct_after = await app.state.db.fetchone("SELECT cursor_json FROM mail_accounts WHERE id = ?", (acct["id"],))
    assert acct_after["cursor_json"] == original_cursor

    # autopilot/status exposes backfill_last_run for Mail Ops progress card
    st = (await client.get("/v1/mail/autopilot/status", headers=AUTH_HEADERS)).json()
    assert st["backfill_last_run"]["job_id"] == job_id


async def test_graph_backfill_ids_batch_and_count() -> None:
    store = EnvSecretStore(
        initial={
            "op://Atrium/Microsoft Entra/client_id": "client-123",
            "op://Atrium/Mail - outlook/msal_cache": "cache",
        }
    )
    fake_cache = MagicMock()
    fake_cache.has_state_changed = False
    fake_app = MagicMock()
    fake_app.get_accounts.return_value = [{"username": "me@outlook.com"}]
    fake_app.acquire_token_silent.return_value = {"access_token": "tok"}

    seen_urls: list[str] = []
    batch_attempts: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if "$batch" in url:
            payload = json.loads(request.content.decode())
            req_ids = [r["url"].split("/me/messages/")[1].split("?")[0] for r in payload["requests"]]
            batch_attempts.append(req_ids)
            responses = []
            for r in payload["requests"]:
                mid = r["url"].split("/me/messages/")[1].split("?")[0]
                if mid == "m-gone":
                    responses.append({"id": r["id"], "status": 404, "body": {}})
                elif mid == "m-retry" and len(batch_attempts) == 1:
                    responses.append({"id": r["id"], "status": 429, "headers": {"Retry-After": "0"}, "body": {}})
                else:
                    responses.append(
                        {
                            "id": r["id"],
                            "status": 200,
                            "body": {
                                "id": mid,
                                "subject": f"Subj {mid}",
                                "from": {"emailAddress": {"address": "a@example.com"}},
                                "receivedDateTime": "2026-12-01T10:00:00Z",
                                "body": {"contentType": "text", "content": "Hello"},
                            },
                        }
                    )
            return httpx.Response(200, json={"responses": responses})
        if "%24count=true" in url or "$count=true" in url:
            assert request.headers.get("ConsistencyLevel") == "eventual"
            return httpx.Response(200, json={"@odata.count": 1435, "value": [{"id": "m1"}]})
        if "page=2" in url:
            return httpx.Response(200, json={"value": [{"id": "m-gone"}, {"id": "m-retry"}]})
        return httpx.Response(
            200,
            json={
                "value": [{"id": "m1"}],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?page=2",
            },
        )

    prov = MsGraphMailProvider(
        label="outlook",
        email_address="me@outlook.com",
        secret_ref="op://Atrium/Mail - outlook/msal_cache",
        client_id_ref="op://Atrium/Microsoft Entra/client_id",
        secret_store=store,
        transport=httpx.MockTransport(handler),
    )
    since = datetime.now(timezone.utc) - timedelta(days=180)
    with (
        patch("atrium.modules.mail.providers.ms_graph.msal.SerializableTokenCache", return_value=fake_cache),
        patch("atrium.modules.mail.providers.ms_graph.msal.PublicClientApplication", return_value=fake_app),
        patch("atrium.modules.mail.providers.ms_graph.asyncio.sleep", return_value=None),
    ):
        ids = await prov.list_inbox_ids_since(since=since)
        assert ids == ["m1", "m-gone", "m-retry"]

        msgs = await prov.fetch_inbox_messages_by_ids(ids=ids)
        assert [m.external_id for m in msgs] == ["m1", "m-retry"]
        assert batch_attempts == [["m1", "m-gone", "m-retry"], ["m-retry"]]

        _page, _next, total_est = await prov.list_inbox_page_since(since=since, page_size=5)
        assert total_est == 1435


async def test_minimal_noise_dropbox_learns_rule_and_sweeps_to_archive(tmp_path) -> None:
    from atrium.modules.mail.filing import feedback_folder_map

    fmap = feedback_folder_map("Atrium", layout="minimal")
    assert fmap == {"finance": "Records", "reading": "Reading", "noise": "Noise"}
    assert "Archive" not in fmap.values()

    settings = make_settings(
        tmp_path,
        mail_filing_mode="auto_file",
        mail_auto_learn_moves=True,
        mail_layout="minimal",
        mail_draft_folder_name="Draft",
    )
    db = Database(settings.db_path)
    await db.connect()
    try:
        acct = await add_mail_account(
            db,
            label="gmail",
            provider="imap",
            email_address="me@gmail.com",
            secret_ref="op://Atrium/Mail - gmail/password",
            filing_mode="auto_file",
        )
        now = utc_now_iso()
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, internet_msg_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, filed_label, triaged_at) "
            "VALUES ('n1', 'usr_admin', ?, '42', '<n1@ex.com>', 'Promo <spammer@shop.example>', 'spammer@shop.example', 'shop.example', 'Flash sale', 'Buy', 'needs_attention', 0.9, 3, 'Sale', 0, 'INBOX', ?)",
            (acct["id"], now),
        )

        swept: list[dict[str, Any]] = []

        class _NoiseDropBox:
            async def scan_folder_feedback(self, **kwargs):
                assert kwargs["folder_map"]["noise"] == "Noise"
                return [
                    FolderFeedbackMove(
                        item_id="n1",
                        new_category="noise",
                        new_label="Noise",
                        message_ref="99:42:Noise",
                    )
                ]

            async def file_message(self, **kwargs):
                swept.append(kwargs)
                return {"message_ref": "99:100:[Gmail]/All Mail", "destination_folder": "Archive"}

        learned = await sync_folder_feedback(db, account=acct, provider=_NoiseDropBox(), settings=settings)
        assert len(learned) == 1
        assert learned[0]["new_category"] == "noise"
        assert swept == [{"message_ref": "99:42:Noise", "destination_folder": "Archive"}]

        item = await db.fetchone("SELECT category, filed_label FROM mail_items WHERE id = 'n1'")
        assert item["category"] == "noise"
        assert item["filed_label"] == "Archive"

        rule = await db.fetchone("SELECT pattern, category, source FROM mail_rules WHERE pattern = 'spammer@shop.example'")
        assert rule["category"] == "noise"
        assert rule["source"] == "mailbox_move"
    finally:
        await db.close()

