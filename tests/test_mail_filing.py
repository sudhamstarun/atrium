"""Tests for Phase 4 safe 3-mode filing, 15-min OTP auto-expiry, IMAP/Graph filing & drafting."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from atrium.core.db import Database
from atrium.core.secrets import EnvSecretStore
from atrium.modules.mail.filing import apply_filing_for_item, plan_filing_action, sweep_expired_otp_items
from atrium.modules.mail.module import add_mail_account
from atrium.modules.mail.providers.base import DraftResult, FilingAction, FilingResult, MailProviderError
from atrium.modules.mail.providers.imap import ImapMailProvider
from atrium.modules.mail.providers.ms_graph import (
    GRAPH_FILING_SCOPES,
    GRAPH_READ_ONLY_SCOPES,
    MsGraphMailProvider,
)
from tests.conftest import AUTH_HEADERS, make_ollama_transport, make_settings, make_sse_bytes


def test_static_safety_zero_send_zero_delete_and_opt_in_readwrite() -> None:
    """Confirm zero smtplib, zero Mail.Send, zero Graph DELETE, and Mail.ReadWrite confined to ms_graph."""
    atrium_root = Path(__file__).resolve().parent.parent / "atrium"
    always_forbidden = [
        "smtplib",
        "Mail" + ".Send",
        "client.delete(",
        "httpx.delete(",
    ]
    mail_only_forbidden = ['"DELETE"', "'DELETE'"]
    violations: list[str] = []
    readwrite_files: list[str] = []

    for py_file in atrium_root.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        for token in always_forbidden:
            if token in text:
                violations.append(f"{py_file}: contains forbidden token {token!r}")
        if "modules" in py_file.parts and "mail" in py_file.parts:
            for token in mail_only_forbidden:
                if token in text:
                    violations.append(f"{py_file}: contains forbidden token {token!r}")
        if "Mail" + ".ReadWrite" in text:
            readwrite_files.append(py_file.name)

    assert violations == [], "\n".join(violations)
    assert set(readwrite_files).issubset({"ms_graph.py", "cli.py"})
    assert GRAPH_READ_ONLY_SCOPES == ["Mail.Read"]
    assert GRAPH_FILING_SCOPES == ["Mail.ReadWrite"]


def test_plan_filing_action_confidence_failsafe_and_modes() -> None:
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(minutes=5)).isoformat()
    expired = (now - timedelta(minutes=20)).isoformat()

    # Low confidence ALWAYS coerces to needs_attention & never archives
    low_conf = plan_filing_action(
        category="noise",
        confidence=0.79,
        received_at=expired,
        filing_mode="auto_file",
        min_confidence=0.80,
        now=now,
    )
    assert low_conf.label == "Atrium/Attention"
    assert low_conf.archive_from_inbox is False
    assert low_conf.mark_read is False
    assert low_conf.next_status == "labeled"

    # shadow mode performs zero external writes
    sh = plan_filing_action(
        category="noise",
        confidence=0.99,
        received_at=expired,
        filing_mode="shadow",
        now=now,
    )
    assert sh.apply_external is False
    assert sh.archive_from_inbox is False
    assert sh.next_status == "shadow"

    # label_only applies labels without archiving or marking read
    lo = plan_filing_action(
        category="noise",
        confidence=0.99,
        received_at=expired,
        filing_mode="label_only",
        now=now,
    )
    assert lo.apply_external is True
    assert lo.label == "Atrium/Noise"
    assert lo.archive_from_inbox is False
    assert lo.mark_read is False
    assert lo.next_status == "labeled"

    # auto_file: paper_trail & reading archive unread; noise marks read + archives
    pt = plan_filing_action(
        category="paper_trail",
        confidence=0.95,
        received_at=fresh,
        filing_mode="auto_file",
        now=now,
    )
    assert pt.label == "Atrium/Paper Trail"
    assert pt.folder_name == "Atrium - Paper Trail"
    assert pt.archive_from_inbox is True
    assert pt.mark_read is False
    assert pt.next_status == "filed"

    nz = plan_filing_action(
        category="noise",
        confidence=0.95,
        received_at=fresh,
        filing_mode="auto_file",
        now=now,
    )
    assert nz.archive_from_inbox is True
    assert nz.mark_read is True
    assert nz.next_status == "filed"

    # security_otp: 15-minute grace window then auto-archive + mark read
    otp_fresh = plan_filing_action(
        category="security_otp",
        confidence=0.95,
        received_at=fresh,
        filing_mode="auto_file",
        otp_expiry_minutes=15,
        now=now,
    )
    assert otp_fresh.archive_from_inbox is False
    assert otp_fresh.next_status == "pending_expiry"

    otp_old = plan_filing_action(
        category="security_otp",
        confidence=0.95,
        received_at=expired,
        filing_mode="auto_file",
        otp_expiry_minutes=15,
        now=now,
    )
    assert otp_old.archive_from_inbox is True
    assert otp_old.mark_read is True
    assert otp_old.next_status == "filed"


async def test_otp_expiry_sweep_archives_only_expired(tmp_path: Path) -> None:
    db = Database(tmp_path / "otp.db")
    await db.connect()
    try:
        acct = await add_mail_account(
            db,
            label="gmail",
            provider="imap",
            email_address="me@gmail.com",
            secret_ref="op://Atrium/Mail - gmail/password",
        )
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        await db.execute(
            "INSERT INTO mail_items (id, account_id, external_id, sender, subject, received_at, snippet, category, confidence, urgency, summary, dismissed, filing_status, uidvalidity, triaged_at) "
            "VALUES ('otp-old', ?, '10', 'auth@svc.example', 'Code 111111', ?, '', 'security_otp', 0.99, 2, 'OTP', 0, 'pending_expiry', 777, ?)",
            (acct["id"], (now - timedelta(minutes=16)).isoformat(), now.isoformat()),
        )
        await db.execute(
            "INSERT INTO mail_items (id, account_id, external_id, sender, subject, received_at, snippet, category, confidence, urgency, summary, dismissed, filing_status, uidvalidity, triaged_at) "
            "VALUES ('otp-new', ?, '11', 'auth@svc.example', 'Code 222222', ?, '', 'security_otp', 0.99, 2, 'OTP', 0, 'pending_expiry', 777, ?)",
            (acct["id"], (now - timedelta(minutes=5)).isoformat(), now.isoformat()),
        )

        filed_calls: list[tuple[str, FilingAction]] = []

        class _FakeProvider:
            async def apply_filing(self, *, external_id, action, **_kwargs):
                filed_calls.append((external_id, action))
                return FilingResult(status=action.next_status)

        acct_row = await db.fetchone("SELECT * FROM mail_accounts WHERE id = ?", (acct["id"],))
        settings = make_settings(tmp_path, mail_filing_mode="auto_file", mail_otp_expiry_minutes=15)
        outcomes = await sweep_expired_otp_items(
            db,
            account=acct_row,
            provider=_FakeProvider(),
            settings=settings,
            now=now,
        )
        assert len(outcomes) == 1
        assert filed_calls[0][0] == "10"
        assert filed_calls[0][1].archive_from_inbox is True
        assert filed_calls[0][1].mark_read is True

        old_row = await db.fetchone("SELECT filing_status, filed_at FROM mail_items WHERE id = 'otp-old'")
        new_row = await db.fetchone("SELECT filing_status, filed_at FROM mail_items WHERE id = 'otp-new'")
        assert old_row["filing_status"] == "filed" and old_row["filed_at"] is not None
        assert new_row["filing_status"] == "pending_expiry" and new_row["filed_at"] is None
    finally:
        await db.close()


async def test_imap_apply_filing_uidvalidity_guard_and_copy_order() -> None:
    store = EnvSecretStore(initial={"op://Atrium/Mail - gmail/password": "app-pw"})
    provider = ImapMailProvider(
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
        secret_store=store,
    )
    action = FilingAction(
        label="Atrium/Noise",
        folder_name="Atrium - Noise",
        archive_from_inbox=True,
        mark_read=True,
        next_status="filed",
    )

    # 1. Missing UIDVALIDITY MUST fail closed with zero COPY/STORE/EXPUNGE
    bad_imap = MagicMock()
    bad_imap.select.return_value = ("OK", [b"1"])
    bad_imap.response.return_value = ("UIDVALIDITY", [b"999"])
    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=bad_imap):
        with pytest.raises(MailProviderError, match="Missing expected UIDVALIDITY"):
            await provider.apply_filing(external_id="42", action=action, expected_uidvalidity=None)
    bad_imap.uid.assert_not_called()
    bad_imap.expunge.assert_not_called()

    # 2. UIDVALIDITY mismatch MUST abort with zero COPY/STORE/EXPUNGE
    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=bad_imap):
        with pytest.raises(MailProviderError, match="UIDVALIDITY mismatch"):
            await provider.apply_filing(external_id="42", action=action, expected_uidvalidity=777)
    bad_imap.uid.assert_not_called()
    bad_imap.expunge.assert_not_called()

    # 3. Matching UIDVALIDITY executes STORE \Seen BEFORE COPY, and DELETE+EXPUNGE AFTER COPY
    calls: list[tuple[Any, ...]] = []
    good_imap = MagicMock()
    good_imap.select.return_value = ("OK", [b"1"])
    good_imap.response.return_value = ("UIDVALIDITY", [b"777"])
    good_imap.create.side_effect = lambda m: (calls.append(("CREATE", m)) or ("OK", []))
    good_imap.uid.side_effect = lambda cmd, *args: (calls.append((cmd, *args)) or ("OK", []))
    good_imap.expunge.side_effect = lambda: (calls.append(("EXPUNGE",)) or ("OK", []))

    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=good_imap):
        res = await provider.apply_filing(external_id="42", action=action, expected_uidvalidity=777)

    assert res.status == "filed"
    assert calls == [
        ("CREATE", '"Atrium/Noise"'),
        ("STORE", "42", "+FLAGS", "(\\Seen)"),
        ("COPY", "42", '"Atrium/Noise"'),
        ("STORE", "42", "+FLAGS", "(\\Deleted)"),
        ("EXPUNGE",),
    ]


async def test_legacy_imap_item_without_uidvalidity_skips_safely(tmp_path: Path) -> None:
    db = Database(tmp_path / "legacy_imap.db")
    await db.connect()
    try:
        acct = await add_mail_account(
            db,
            label="gmail",
            provider="imap",
            email_address="me@gmail.com",
            secret_ref="op://Atrium/Mail - gmail/password",
        )
        await db.execute(
            "UPDATE mail_accounts SET cursor_json = ? WHERE id = ?",
            (json.dumps({"uidvalidity": 777, "last_uid": 50}), acct["id"]),
        )
        await db.execute(
            "INSERT INTO mail_items (id, account_id, external_id, sender, subject, received_at, snippet, category, confidence, urgency, summary, dismissed, filing_status, uidvalidity, triaged_at) "
            "VALUES ('legacy-1', ?, '42', 'promo@shop.example', 'Sale', '2026-12-30T10:00:00Z', '', 'noise', 0.99, 1, 'Sale', 0, 'pending', NULL, '2026-12-30T10:00:00Z')",
            (acct["id"],),
        )
        called = False

        class _ShouldNotBeCalled:
            async def apply_filing(self, **_kwargs):
                nonlocal called
                called = True
                return FilingResult(status="filed")

        acct_row = await db.fetchone("SELECT * FROM mail_accounts WHERE id = ?", (acct["id"],))
        item_row = await db.fetchone("SELECT * FROM mail_items WHERE id = 'legacy-1'")
        settings = make_settings(tmp_path, mail_filing_mode="auto_file")
        outcome = await apply_filing_for_item(
            db,
            account=acct_row,
            provider=_ShouldNotBeCalled(),
            item=item_row,
            settings=settings,
        )
        assert called is False
        assert outcome["status"] == "skipped"
        assert outcome["reason"] == "missing_uidvalidity"
        refreshed = await db.fetchone("SELECT filing_status, filing_error FROM mail_items WHERE id = 'legacy-1'")
        assert refreshed["filing_status"] == "skipped"
        assert refreshed["filing_error"] is None
    finally:
        await db.close()


async def test_imap_create_draft_appends_to_gmail_drafts() -> None:
    store = EnvSecretStore(initial={"op://Atrium/Mail - gmail/password": "app-pw"})
    provider = ImapMailProvider(
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
        secret_store=store,
    )
    fake_imap = MagicMock()
    fake_imap.append.return_value = ("OK", [b"[APPENDUID 12 88] (Success)"])

    with patch("atrium.modules.mail.providers.imap.imaplib.IMAP4_SSL", return_value=fake_imap):
        res = await provider.create_draft(
            external_id="42",
            to_address="alice@example.com",
            subject="Re: Lunch?",
            body_text="Sure, 12:30 works!",
            in_reply_to="<orig@example.com>",
            references="<orig@example.com>",
        )

    assert res.provider_draft_id == "88"
    mailbox, flags, _ts, payload = fake_imap.append.call_args.args
    assert mailbox == '"[Gmail]/Drafts"'
    assert flags == "\\Draft"
    raw_msg = payload.decode("utf-8")
    assert "In-Reply-To: <orig@example.com>" in raw_msg
    assert "References: <orig@example.com>" in raw_msg
    assert "Subject: Re: Lunch?" in raw_msg
    assert "Sure, 12:30 works!" in raw_msg


async def test_graph_apply_filing_and_create_draft() -> None:
    store = EnvSecretStore(
        initial={
            "op://Atrium/Microsoft Entra/client_id": "cid",
            "op://Atrium/Mail - outlook/msal_cache": "cache",
        }
    )
    fake_cache = MagicMock()
    fake_cache.has_state_changed = False
    fake_app = MagicMock()
    fake_app.get_accounts.return_value = [{"username": "me@outlook.com"}]
    fake_app.acquire_token_silent.return_value = {"access_token": "tok"}

    requests_seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        requests_seen.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path.endswith("/childFolders"):
            return httpx.Response(200, json={"value": []})
        if request.method == "POST" and request.url.path.endswith("/me/mailFolders"):
            return httpx.Response(201, json={"id": "folder-paper-trail"})
        if request.method == "POST" and request.url.path.endswith("/move"):
            return httpx.Response(201, json={"id": "m1-moved"})
        if request.method == "POST" and request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "graph-draft-99"})
        return httpx.Response(200, json={"id": "ok"})

    # Read-only provider MUST refuse write actions
    ro_provider = MsGraphMailProvider(
        label="outlook",
        email_address="me@outlook.com",
        secret_ref="op://Atrium/Mail - outlook/msal_cache",
        client_id_ref="op://Atrium/Microsoft Entra/client_id",
        secret_store=store,
        graph_scope_mode="read_only",
        transport=httpx.MockTransport(handler),
    )
    action = FilingAction(
        label="Atrium/Paper Trail",
        folder_name="Atrium - Paper Trail",
        archive_from_inbox=True,
        mark_read=False,
        next_status="filed",
    )
    with pytest.raises(MailProviderError, match="upgrade-outlook"):
        await ro_provider.apply_filing(external_id="m1", action=action)

    # Upgraded opt-in provider succeeds with Mail.ReadWrite
    rw_provider = MsGraphMailProvider(
        label="outlook",
        email_address="me@outlook.com",
        secret_ref="op://Atrium/Mail - outlook/msal_cache",
        client_id_ref="op://Atrium/Microsoft Entra/client_id",
        secret_store=store,
        graph_scope_mode="read_write",
        transport=httpx.MockTransport(handler),
    )
    with (
        patch("atrium.modules.mail.providers.ms_graph.msal.SerializableTokenCache", return_value=fake_cache),
        patch("atrium.modules.mail.providers.ms_graph.msal.PublicClientApplication", return_value=fake_app),
    ):
        f_res = await rw_provider.apply_filing(external_id="m1", action=action, folder_ids={})
        assert fake_app.acquire_token_silent.call_args.kwargs["scopes"] == ["Mail.ReadWrite"]
        assert f_res.status == "filed"
        assert f_res.folder_ids == {"Atrium - Paper Trail": "folder-paper-trail"}
        assert f_res.moved_external_id == "m1-moved"

        d_res = await rw_provider.create_draft(
            external_id=f_res.moved_external_id,
            to_address="a@b.com",
            subject="Re: Receipt",
            body_text="Thanks!",
        )
        assert d_res.provider_draft_id == "graph-draft-99"

    methods_paths = [(m, p) for m, p, _ in requests_seen]
    assert ("PATCH", "/v1.0/me/messages/m1") in methods_paths
    assert ("POST", "/v1.0/me/mailFolders") in methods_paths
    assert ("POST", "/v1.0/me/messages/m1/move") in methods_paths
    assert ("POST", "/v1.0/me/messages/m1-moved/createReply") in methods_paths
    assert ("PATCH", "/v1.0/me/messages/graph-draft-99") in methods_paths
    assert all(m != "DELETE" for m, _, _ in requests_seen)


async def test_filing_updates_mail_item_external_id_on_graph_move(tmp_path: Path) -> None:
    db = Database(tmp_path / "graph_move.db")
    await db.connect()
    try:
        acct = await add_mail_account(
            db,
            label="outlook",
            provider="ms_graph",
            email_address="me@outlook.com",
            secret_ref="op://Atrium/Mail - outlook/msal_cache",
        )
        await db.execute(
            "INSERT INTO mail_items (id, account_id, external_id, sender, subject, received_at, snippet, category, confidence, urgency, summary, dismissed, filing_status, triaged_at) "
            "VALUES ('g1', ?, 'orig-graph-id', 'bank@ex.com', 'Statement', '2026-12-30T10:00:00Z', '', 'paper_trail', 0.99, 2, 'Stmt', 0, 'pending', '2026-12-30T10:00:00Z')",
            (acct["id"],),
        )

        class _MovingGraphProvider:
            async def apply_filing(self, **_kwargs):
                return FilingResult(
                    status="filed",
                    folder_ids={"Atrium - Paper Trail": "fid-1"},
                    moved_external_id="new-graph-id",
                )

        acct_row = await db.fetchone("SELECT * FROM mail_accounts WHERE id = ?", (acct["id"],))
        item_row = await db.fetchone("SELECT * FROM mail_items WHERE id = 'g1'")
        settings = make_settings(tmp_path, mail_filing_mode="auto_file")
        await apply_filing_for_item(
            db,
            account=acct_row,
            provider=_MovingGraphProvider(),
            item=item_row,
            settings=settings,
        )
        refreshed = await db.fetchone("SELECT external_id, filing_status FROM mail_items WHERE id = 'g1'")
        assert refreshed["external_id"] == "new-graph-id"
        assert refreshed["filing_status"] == "filed"
        acct_after = await db.fetchone("SELECT config_json FROM mail_accounts WHERE id = ?", (acct["id"],))
        assert json.loads(acct_after["config_json"])["folder_ids"] == {"Atrium - Paper Trail": "fid-1"}
    finally:
        await db.close()


async def test_draft_generation_uses_style_guide_and_push_api(make_client, tmp_path: Path) -> None:
    style_file = tmp_path / "mail_style.md"
    style_file.write_text("Keep replies under 2 sentences. Sign off with 'Cheers, Tarun'.", encoding="utf-8")

    captured_prompts: list[str] = []
    captured_models: list[str] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        captured_models.append(payload.get("model", ""))
        captured_prompts.append(payload["messages"][0]["content"])
        return httpx.Response(
            200,
            content=make_sse_bytes([{"choices": [{"index": 0, "delta": {"content": "Sounds great, see you then.\nCheers, Tarun"}, "finish_reason": "stop"}]}]),
            headers={"content-type": "text/event-stream"},
        )

    class _DraftProvider:
        async def create_draft(self, **_kwargs) -> DraftResult:
            return DraftResult(provider_draft_id="draft-ext-1")

    settings = make_settings(tmp_path, mail_style_path=style_file, draft_model="qwen4:latest")
    client, app = await make_client(
        settings=settings,
        mail_provider_factory=lambda _a, _s, _c: _DraftProvider(),
        transport=make_ollama_transport(chat_handler=chat_handler),
    )

    acct = await add_mail_account(
        app.state.db,
        label="gmail",
        provider="imap",
        email_address="me@gmail.com",
        secret_ref="op://Atrium/Mail - gmail/password",
    )
    await app.state.db.execute(
        "INSERT INTO mail_items (id, account_id, external_id, internet_msg_id, sender, sender_email, sender_domain, subject, snippet, category, confidence, urgency, summary, dismissed, triaged_at) "
        "VALUES ('i1', ?, 'uid-5', '<msg5@ex.com>', 'Bob <bob@ex.com>', 'bob@ex.com', 'ex.com', 'Project sync', 'Can we meet?', 'needs_attention', 0.95, 4, 'Sync request', 0, '2026-12-30T10:00:00Z')",
        (acct["id"],),
    )

    gen_resp = await client.post(
        "/v1/mail/items/i1/draft",
        headers=AUTH_HEADERS,
        json={"instructions": "Confirm tomorrow"},
    )
    assert gen_resp.status_code == 201
    draft = gen_resp.json()["draft"]
    assert draft["status"] == "local"
    assert draft["to_address"] == "bob@ex.com"
    assert draft["subject"] == "Re: Project sync"
    assert draft["model_used"] == "qwen4:latest"
    assert captured_models == ["qwen4:latest"]
    assert "Cheers, Tarun" in captured_prompts[0]

    # Edit draft body locally
    patch_resp = await client.patch(
        f"/v1/mail/drafts/{draft['id']}",
        headers=AUTH_HEADERS,
        json={"body_text": "Yes, tomorrow works.\nCheers, Tarun"},
    )
    assert patch_resp.status_code == 200
    assert "Yes, tomorrow works." in patch_resp.json()["draft"]["body_text"]

    # Push to Drafts folder (never sends)
    push_resp = await client.post(f"/v1/mail/drafts/{draft['id']}/push", headers=AUTH_HEADERS)
    assert push_resp.status_code == 200
    pushed = push_resp.json()["draft"]
    assert pushed["status"] == "pushed"
    assert pushed["provider_draft_id"] == "draft-ext-1"

    audit = (await client.get("/v1/audit?module=mail", headers=AUTH_HEADERS)).json()["entries"]
    assert any(e["action"] == "mail.draft_pushed" and e["target_id"] == draft["id"] for e in audit)
