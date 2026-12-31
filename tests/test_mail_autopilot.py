"""Phase 6 tests for Layer 2 Invisible Inbox Butler (contacts, 3-tier triage, auto-draft, draft watcher, move learning, retention)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import httpx

from atrium.core.db import Database, new_id, utc_now_iso
from atrium.core.llm import LLMClient
from atrium.core.scheduler import JobContext
from atrium.core.secrets import EnvSecretStore
from atrium.modules.mail.contacts import lookup_contact_signals, sync_sent_contacts_for_account
from atrium.modules.mail.drafting import auto_draft_for_item, process_draft_trigger_folder
from atrium.modules.mail.filing import (
    master_category_definitions,
    plan_filing_action,
    prune_retention_data,
    sync_folder_feedback,
)
from atrium.modules.mail.module import add_mail_account
from atrium.modules.mail.providers.base import (
    DraftTriggerMessage,
    FetchResult,
    FolderFeedbackMove,
    LiveMessageDetail,
    RawMessage,
    SentContactEntry,
)
from atrium.modules.mail.providers.ms_graph import MsGraphMailProvider
from atrium.modules.mail.triage import (
    TriageResult,
    should_escalate_to_smart_model,
    sync_and_triage_account,
)
from tests.conftest import make_ollama_transport, make_settings, make_sse_bytes


async def test_sent_contacts_graph_and_tenancy_isolation(tmp_path) -> None:
    db = Database(tmp_path / "contacts.db")
    await db.connect()
    try:
        await db.execute(
            "INSERT INTO users (id, slug, email, display_name, role, created_at) VALUES ('usr_bob', 'bob', 'bob@ex.com', 'Bob', 'member', ?)",
            (utc_now_iso(),),
        )
        alice_acct = await add_mail_account(
            db,
            label="gmail",
            provider="imap",
            email_address="alice@gmail.com",
            secret_ref="op://Atrium/Mail - gmail/password",
            user_id="usr_admin",
        )

        class _SentProvider:
            async def fetch_sent_contacts(self, limit: int = 200):
                return [
                    SentContactEntry(
                        email="friend@example.com",
                        display_name="Best Friend",
                        sent_at="2026-12-29T10:00:00Z",
                        internet_msg_id="<sent-123@gmail.com>",
                    ),
                    SentContactEntry(
                        email="friend@example.com",
                        display_name="Best Friend",
                        sent_at="2026-12-30T10:00:00Z",
                        internet_msg_id="<sent-456@gmail.com>",
                    ),
                ]

        stats = await sync_sent_contacts_for_account(db, account=alice_acct, provider=_SentProvider(), force=True)
        assert stats["contacts_upserted"] == 1
        assert stats["msgids_upserted"] == 2

        known, reply_to_me = await lookup_contact_signals(
            db,
            user_id="usr_admin",
            account_id=alice_acct["id"],
            sender_email="friend@example.com",
            in_reply_to="<sent-123@gmail.com>",
        )
        assert known is True
        assert reply_to_me is True

        # Bob must NEVER see Alice's contacts
        b_known, b_reply = await lookup_contact_signals(
            db,
            user_id="usr_bob",
            account_id=alice_acct["id"],
            sender_email="friend@example.com",
            in_reply_to="<sent-123@gmail.com>",
        )
        assert b_known is False
        assert b_reply is False
    finally:
        await db.close()


def test_three_tier_escalation_rules_and_outlook_master_colors() -> None:
    # Confident non-reply noise stays on fast model
    assert (
        should_escalate_to_smart_model(
            TriageResult(category="noise", confidence=0.95, urgency=1, needs_reply=False),
            is_known_contact=False,
            is_reply_to_me=False,
            is_bulk=True,
            is_noreply=True,
            escalation_threshold=0.85,
        )
        is False
    )
    # Low confidence (< 0.85) escalates
    assert (
        should_escalate_to_smart_model(
            TriageResult(category="reading", confidence=0.82, urgency=2),
            is_known_contact=False,
            is_reply_to_me=False,
            is_bulk=False,
            is_noreply=False,
            escalation_threshold=0.85,
        )
        is True
    )
    # Conflict: known contact classified as noise escalates
    assert (
        should_escalate_to_smart_model(
            TriageResult(category="noise", confidence=0.97, urgency=1),
            is_known_contact=True,
            is_reply_to_me=False,
            is_bulk=False,
            is_noreply=False,
        )
        is True
    )
    # needs_reply on real human needs_attention escalates
    assert (
        should_escalate_to_smart_model(
            TriageResult(category="needs_attention", confidence=0.95, urgency=4, needs_reply=True),
            is_known_contact=False,
            is_reply_to_me=False,
            is_bulk=False,
            is_noreply=False,
        )
        is True
    )

    # Check Outlook Master Category colors & urgent flagging
    defs = {d["displayName"]: d["color"] for d in master_category_definitions("Atrium")}
    assert defs["Atrium: Attention"] == "preset0"
    assert defs["Atrium: Security"] == "preset3"
    assert defs["Atrium: Finance"] == "preset4"
    assert defs["Atrium: Deliveries"] == "preset7"
    assert defs["Atrium: Jobs"] == "preset5"
    assert defs["Atrium: Reading"] == "preset8"
    assert defs["Atrium: Noise"] == "preset12"

    urgent = plan_filing_action(
        category="needs_attention",
        confidence=0.99,
        received_at=utc_now_iso(),
        filing_mode="auto_file",
        urgency=5,
        flag_min_urgency=4,
        nested_folders=True,
    )
    assert urgent.flag_important is True
    assert urgent.archive_from_inbox is False
    assert urgent.parent_folder == "Atrium"
    assert urgent.child_folder == "Attention"


async def test_autopilot_auto_draft_dedup_and_skip_noreply(tmp_path) -> None:
    settings = make_settings(
        tmp_path,
        mail_filing_mode="auto_file",
        mail_auto_draft_enabled=True,
        draft_model="qwen4:latest",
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
        await db.execute("UPDATE users SET mail_style_md = ? WHERE id = 'usr_admin'", ("Sign off with Cheers, Tarun.",))

        composed: list[dict[str, Any]] = []

        class _Provider:
            async def fetch_sent_contacts(self, limit: int = 200):
                return []

            async def fetch_messages(self, **_kwargs):
                return FetchResult(
                    messages=[
                        RawMessage(
                            external_id="101",
                            internet_msg_id="<h1@ex.com>",
                            thread_root_id="thread-abc",
                            sender="Bob <bob@ex.com>",
                            sender_email="bob@ex.com",
                            sender_domain="ex.com",
                            subject="Coffee Friday?",
                            body_text="Hey, want to grab coffee Friday at 10?",
                            received_at=utc_now_iso(),
                            uidvalidity=55,
                        ),
                        RawMessage(
                            external_id="102",
                            internet_msg_id="<h2@ex.com>",
                            in_reply_to="<h1@ex.com>",
                            thread_root_id="thread-abc",
                            sender="Bob <bob@ex.com>",
                            sender_email="bob@ex.com",
                            sender_domain="ex.com",
                            subject="Re: Coffee Friday?",
                            body_text="Actually make it 11?",
                            received_at=utc_now_iso(),
                            uidvalidity=55,
                        ),
                        RawMessage(
                            external_id="103",
                            internet_msg_id="<nr1@ex.com>",
                            sender="NoReply <noreply@ex.com>",
                            sender_email="noreply@ex.com",
                            sender_domain="ex.com",
                            subject="Confirm your request",
                            body_text="Reply not monitored.",
                            received_at=utc_now_iso(),
                            uidvalidity=55,
                        ),
                    ],
                    cursor={"uidvalidity": 55, "last_uid": 103},
                )

            async def apply_filing(self, **_kwargs):
                return None

            async def compose_draft(self, **kwargs):
                composed.append(kwargs)
                return {"draft_ref": f"55:{len(composed)}:[Gmail]/Drafts"}

        models_called: list[str] = []

        def llm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            models_called.append(body.get("model", ""))
            if "draft a plain-text reply" in json.dumps(body.get("messages", [])).lower():
                return httpx.Response(
                    200,
                    content=make_sse_bytes([{"choices": [{"delta": {"content": "Sure, Friday works! Cheers, Tarun."}}]}]),
                )
            triage_json = json.dumps(
                {"category": "needs_attention", "confidence": 0.96, "urgency": 4, "needs_reply": True, "summary": "Coffee?", "action_hint": "Reply"}
            )
            if request.url.path == "/api/chat":
                return httpx.Response(
                    200,
                    json={"message": {"role": "assistant", "content": triage_json}, "done": True},
                )
            return httpx.Response(
                200,
                content=make_sse_bytes([{"choices": [{"delta": {"content": triage_json}}]}]),
            )

        llm = LLMClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(llm_handler))
        await llm.start()
        ctx = JobContext(job_id="j1", db=db, llm=llm, registry=MagicMock(), settings=settings, payload={})

        res = await sync_and_triage_account(ctx, account=acct, provider=_Provider())
        # Max 1 draft per thread ("thread-abc"), noreply skipped completely!
        assert res["drafted"] == 1
        assert len(composed) == 1
        assert composed[0]["to"] == "bob@ex.com"
        # Smart model escalation happened for needs_reply=True
        assert "qwen4:latest" in models_called
        assert settings.fast_model in models_called
        await llm.close()
    finally:
        await db.close()


async def test_draft_watcher_dropbox_and_folder_move_learning(tmp_path) -> None:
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

        # 1. Draft watcher polls Atrium/Draft -> drafts reply -> moves back to INBOX tagged Attention
        actions: list[tuple[str, Any]] = []

        class _DropBoxProvider:
            async def list_draft_trigger_messages(self, folder: str = "Atrium/Draft"):
                return [
                    DraftTriggerMessage(
                        message_ref="55:77:Atrium/Draft",
                        folder=folder,
                        external_id="77",
                        internet_msg_id="<drop-1@ex.com>",
                        sender="Dana <dana@ex.com>",
                        subject="Quick question",
                        uidvalidity=55,
                    )
                ]

            async def fetch_message(self, message_ref: str, max_body_chars: int = 4000):
                return LiveMessageDetail(
                    message_ref=message_ref,
                    folder="Atrium/Draft",
                    sender="Dana <dana@ex.com>",
                    sender_email="dana@ex.com",
                    subject="Quick question",
                    body_text="Can you review the doc?",
                    received_at=utc_now_iso(),
                    internet_msg_id="<drop-1@ex.com>",
                )

            async def compose_draft(self, **kwargs):
                actions.append(("compose_draft", kwargs))
                return {"draft_ref": "55:88:[Gmail]/Drafts"}

            async def file_message(self, **kwargs):
                actions.append(("file_message", kwargs))
                return {"message_ref": "55:77:INBOX"}

            async def apply_labels(self, **kwargs):
                actions.append(("apply_labels", kwargs))
                return {"message_ref": "55:77:INBOX"}

        llm = LLMClient(
            base_url="http://127.0.0.1:11434",
            transport=make_ollama_transport(
                chat_handler=lambda _body: httpx.Response(
                    200,
                    content=make_sse_bytes([{"choices": [{"delta": {"content": "Happy to review it today!"}}]}]),
                )
            ),
        )
        await llm.start()
        processed = await process_draft_trigger_folder(db, llm, settings, account=acct, provider=_DropBoxProvider())
        assert len(processed) == 1
        assert [a[0] for a in actions] == ["compose_draft", "file_message", "apply_labels"]
        assert actions[1][1]["destination_folder"] == "INBOX"
        assert "Atrium/Attention" in actions[2][1]["add_labels"]
        await llm.close()

        # 2. Folder move learning learns sender_email rule, NEVER from security_otp
        now = utc_now_iso()
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, internet_msg_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, filed_label, triaged_at) "
            "VALUES ('mv1', 'usr_admin', ?, '1', '<mv1@ex.com>', 'Bill <billing@acme.com>', 'billing@acme.com', 'acme.com', 'Invoice', 'Inv', 'noise', 0.9, 1, 'Inv', 0, 'Atrium/Noise', ?)",
            (acct["id"], now),
        )
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, internet_msg_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, filed_label, triaged_at) "
            "VALUES ('mv2', 'usr_admin', ?, '2', '<mv2@ex.com>', 'Auth <auth@bank.com>', 'auth@bank.com', 'bank.com', 'Code', '123', 'needs_attention', 0.9, 4, 'Code', 0, 'Atrium/Attention', ?)",
            (acct["id"], now),
        )

        class _FeedbackProvider:
            async def scan_folder_feedback(self, **_kwargs):
                return [
                    FolderFeedbackMove(item_id="mv1", new_category="finance", new_label="Atrium/Finance"),
                    FolderFeedbackMove(item_id="mv2", new_category="security_otp", new_label="Atrium/Security"),
                ]

        learned = await sync_folder_feedback(db, account=acct, provider=_FeedbackProvider(), settings=settings)
        assert len(learned) == 1
        assert learned[0]["sender_email"] == "billing@acme.com"
        assert learned[0]["new_category"] == "finance"

        rules = await db.fetchall("SELECT * FROM mail_rules WHERE user_id = 'usr_admin'")
        assert any(r["pattern"] == "billing@acme.com" and r["source"] == "mailbox_move" and r["category"] == "finance" for r in rules)
        assert all(r["pattern"] != "auth@bank.com" for r in rules)

        # 3. Retention pruning trims stale body_text > 30d and old jobs/audit_log > 90d
        old_body_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        old_audit_ts = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, sender, subject, snippet, body_text, category, confidence, urgency, summary, dismissed, received_at, triaged_at) "
            "VALUES ('old1', 'usr_admin', ?, '99', 'a@b.com', 'Old', 'Old', 'Long old body text', 'noise', 0.9, 1, 'Old', 0, ?, ?)",
            (acct["id"], old_body_ts, old_body_ts),
        )
        await db.execute(
            "INSERT INTO jobs (id, user_id, module, name, status, priority, created_at) VALUES ('oldjob', 'usr_admin', 'mail', 'autopilot', 'succeeded', 'low', ?)",
            (old_audit_ts,),
        )
        await db.execute(
            "INSERT INTO audit_log (user_id, actor, module, action, status, created_at) VALUES ('usr_admin', 'test', 'mail', 'mail.filed', 'ok', ?)",
            (old_audit_ts,),
        )
        pruned = await prune_retention_data(db, body_retention_days=30, audit_retention_days=90)
        assert pruned["bodies_trimmed"] == 1
        assert pruned["jobs_pruned"] >= 1
        assert pruned["audit_pruned"] >= 1
        trimmed_row = await db.fetchone("SELECT body_text FROM mail_items WHERE id = 'old1'")
        assert trimmed_row["body_text"] == ""
    finally:
        await db.close()


async def test_imap_and_graph_folder_feedback_edge_cases() -> None:
    from atrium.modules.mail.providers.imap import ImapMailProvider

    store = EnvSecretStore(
        initial={
            "op://Atrium/Mail - gmail/password": "pw",
            "op://Atrium/Microsoft Entra/client_id": "cid",
            "op://Atrium/Mail - outlook/msal_cache": "cache",
        }
    )

    # 1. IMAP dual-labeled message still in its original filed_label must NOT trigger a move
    imap_provider = ImapMailProvider(
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
        secret_store=store,
    )
    selected = {"folder": ""}
    fake_conn = MagicMock()
    fake_conn.login.return_value = ("OK", [b"ok"])

    def _select(folder: str, readonly: bool = False):
        selected["folder"] = folder.strip('"')
        return ("OK", [b"1"])

    fake_conn.select.side_effect = _select

    def _uid(cmd: str, *args: Any):
        if cmd == "SEARCH":
            if selected["folder"] == "Atrium/Finance":
                return ("OK", [b"1 2"])
            if selected["folder"] == "Atrium/Noise":
                return ("OK", [b"1"])
            return ("OK", [b""])
        if cmd == "FETCH":
            uid_str = str(args[0])
            if selected["folder"] == "Atrium/Finance":
                if uid_str == "1":
                    return ("OK", [(b"1 (BODY[HEADER.FIELDS (MESSAGE-ID)] {30})", b"Message-ID: <dual@ex.com>\r\n\r\n")])
                return ("OK", [(b"2 (BODY[HEADER.FIELDS (MESSAGE-ID)] {31})", b"Message-ID: <moved@ex.com>\r\n\r\n")])
            if selected["folder"] == "Atrium/Noise":
                return ("OK", [(b"1 (BODY[HEADER.FIELDS (MESSAGE-ID)] {30})", b"Message-ID: <dual@ex.com>\r\n\r\n")])
        return ("OK", [])

    fake_conn.uid.side_effect = _uid
    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=fake_conn):
        moves = await imap_provider.scan_folder_feedback(
            folder_map={"finance": "Atrium/Finance", "noise": "Atrium/Noise"},
            known_items=[
                {"id": "it-dual", "internet_msg_id": "<dual@ex.com>", "category": "noise", "filed_label": "Atrium/Noise"},
                {"id": "it-moved", "internet_msg_id": "<moved@ex.com>", "category": "noise", "filed_label": "Atrium/Noise"},
            ],
        )
    assert len(moves) == 1
    assert moves[0].item_id == "it-moved"
    assert moves[0].new_category == "finance"

    # 2. Graph scan_folder_feedback discovers uncached Atrium/* subfolders under msgfolderroot
    fake_cache = MagicMock()
    fake_cache.has_state_changed = False
    fake_app = MagicMock()
    fake_app.get_accounts.return_value = [{"username": "me@outlook.com"}]
    fake_app.acquire_token_silent.return_value = {"access_token": "tok"}

    def graph_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/mailFolders/msgfolderroot/childFolders" in url:
            return httpx.Response(200, json={"value": [{"id": "f-atrium", "displayName": "Atrium"}]})
        if "/mailFolders/f-atrium/childFolders" in url:
            return httpx.Response(200, json={"value": [{"id": "f-fin", "displayName": "Finance"}]})
        if "/mailFolders/f-fin/messages" in url:
            return httpx.Response(
                200,
                json={"value": [{"id": "imm-99", "internetMessageId": "<graph-moved@ex.com>"}]},
            )
        return httpx.Response(200, json={"value": []})

    graph_provider = MsGraphMailProvider(
        label="outlook",
        email_address="me@outlook.com",
        secret_ref="op://Atrium/Mail - outlook/msal_cache",
        client_id_ref="op://Atrium/Microsoft Entra/client_id",
        secret_store=store,
        tenant="consumers",
        graph_scope_mode="read_write",
        transport=httpx.MockTransport(graph_handler),
    )
    with (
        patch("atrium.modules.mail.providers.ms_graph.msal.SerializableTokenCache", return_value=fake_cache),
        patch("atrium.modules.mail.providers.ms_graph.msal.PublicClientApplication", return_value=fake_app),
    ):
        g_moves = await graph_provider.scan_folder_feedback(
            folder_map={"finance": "Atrium/Finance"},
            known_items=[
                {"id": "g1", "internet_msg_id": "<graph-moved@ex.com>", "category": "noise", "filed_label": "Atrium/Noise"},
            ],
        )
    assert len(g_moves) == 1
    assert g_moves[0].item_id == "g1"
    assert g_moves[0].new_category == "finance"
    assert g_moves[0].new_label == "Atrium/Finance"


async def test_auto_draft_error_recording_retry_custom_folder_and_scoped_retention(tmp_path) -> None:
    import pytest

    settings = make_settings(tmp_path, mail_filing_mode="auto_file", mail_auto_draft_enabled=True)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.execute(
            "INSERT INTO users (id, slug, email, display_name, role, created_at) VALUES ('usr_bob', 'bob', 'bob@ex.com', 'Bob', 'member', ?)",
            (utc_now_iso(),),
        )
        acct = await add_mail_account(
            db,
            label="work",
            provider="imap",
            email_address="me@work.com",
            secret_ref="op://Atrium/Mail - work/password",
            config={"folder": "WorkInbox"},
            filing_mode="auto_file",
        )
        bob_acct = await add_mail_account(
            db,
            label="bob-mail",
            provider="imap",
            email_address="bob@ex.com",
            secret_ref="op://Atrium/Mail - bob/password",
            user_id="usr_bob",
        )
        now = utc_now_iso()
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, internet_msg_id, thread_root_id, sender, sender_email, sender_domain, subject, snippet, body_text, category, confidence, urgency, summary, dismissed, received_at, triaged_at, uidvalidity) "
            "VALUES ('it-1', 'usr_admin', ?, '42', '<it1@ex.com>', 'thr-1', 'Alice <alice@ex.com>', 'alice@ex.com', 'ex.com', 'Need reply', 'Hi', 'Can you confirm?', 'needs_attention', 0.95, 4, 'Confirm', 0, ?, ?, 77)",
            (acct["id"], now, now),
        )
        item = await db.fetchone("SELECT * FROM mail_items WHERE id = 'it-1'")

        llm = LLMClient(
            base_url="http://127.0.0.1:11434",
            transport=make_ollama_transport(
                chat_handler=lambda _body: httpx.Response(
                    200,
                    content=make_sse_bytes([{"choices": [{"delta": {"content": "Confirmed, thanks!"}}]}]),
                )
            ),
        )
        await llm.start()

        # First attempt fails during provider.compose_draft -> row marked failed
        class _FailProvider:
            async def compose_draft(self, **_kwargs):
                raise RuntimeError("IMAP write timeout")

        with pytest.raises(RuntimeError, match="IMAP write timeout"):
            await auto_draft_for_item(db, llm, settings, account=acct, item=item, provider=_FailProvider())

        failed_row = await db.fetchone("SELECT status, error FROM mail_drafts WHERE item_id = 'it-1'")
        assert failed_row["status"] == "failed"
        assert "IMAP write timeout" in failed_row["error"]

        # Second attempt succeeds (not blocked by failed draft) and uses configured WorkInbox folder
        seen_refs: list[str] = []

        class _OkProvider:
            async def compose_draft(self, **kwargs):
                seen_refs.append(kwargs.get("reply_to_ref", ""))
                return {"draft_ref": "77:99:Drafts"}

        draft_res = await auto_draft_for_item(db, llm, settings, account=acct, item=item, provider=_OkProvider())
        assert draft_res is not None
        assert draft_res["status"] == "pushed"
        assert seen_refs == ["77:42:WorkInbox"]
        await llm.close()

        # Scoped retention pruning: pruning usr_bob must NOT touch usr_admin rows
        old_body_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        old_audit_ts = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, sender, subject, snippet, body_text, category, confidence, urgency, summary, dismissed, received_at, triaged_at) "
            "VALUES ('adm-old', 'usr_admin', ?, '100', 'a@b.com', 'Old', 'Old', 'Admin body', 'noise', 0.9, 1, 'Old', 0, ?, ?)",
            (acct["id"], old_body_ts, old_body_ts),
        )
        await db.execute(
            "INSERT INTO mail_items (id, user_id, account_id, external_id, sender, subject, snippet, body_text, category, confidence, urgency, summary, dismissed, received_at, triaged_at) "
            "VALUES ('bob-old', 'usr_bob', ?, '101', 'a@b.com', 'Old', 'Old', 'Bob body', 'noise', 0.9, 1, 'Old', 0, ?, ?)",
            (bob_acct["id"], old_body_ts, old_body_ts),
        )
        await db.execute(
            "INSERT INTO jobs (id, user_id, module, name, status, priority, created_at) VALUES ('adm-job', 'usr_admin', 'mail', 'autopilot', 'succeeded', 'low', ?)",
            (old_audit_ts,),
        )
        await db.execute(
            "INSERT INTO jobs (id, user_id, module, name, status, priority, created_at) VALUES ('bob-job', 'usr_bob', 'mail', 'autopilot', 'succeeded', 'low', ?)",
            (old_audit_ts,),
        )
        await db.execute(
            "INSERT INTO audit_log (user_id, actor, module, action, status, created_at) VALUES ('usr_admin', 't', 'mail', 'mail.filed', 'ok', ?)",
            (old_audit_ts,),
        )
        await db.execute(
            "INSERT INTO audit_log (user_id, actor, module, action, status, created_at) VALUES ('usr_bob', 't', 'mail', 'mail.filed', 'ok', ?)",
            (old_audit_ts,),
        )

        pruned_bob = await prune_retention_data(db, body_retention_days=30, audit_retention_days=90, user_id="usr_bob")
        assert pruned_bob == {"bodies_trimmed": 1, "jobs_pruned": 1, "audit_pruned": 1}

        adm_item = await db.fetchone("SELECT body_text FROM mail_items WHERE id = 'adm-old'")
        bob_item = await db.fetchone("SELECT body_text FROM mail_items WHERE id = 'bob-old'")
        assert adm_item["body_text"] == "Admin body"
        assert bob_item["body_text"] == ""
        assert (await db.fetchone("SELECT id FROM jobs WHERE id = 'adm-job'")) is not None
        assert (await db.fetchone("SELECT id FROM jobs WHERE id = 'bob-job'")) is None
    finally:
        await db.close()
