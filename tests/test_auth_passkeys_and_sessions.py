"""Tests for Phase 5 Passkeys (WebAuthn), invite-only onboarding, HttpOnly sessions, CSRF, and scoped PATs."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from atrium.core.auth import (
    ADMIN_USER_ID,
    create_invite,
    create_user_token,
    hash_token,
)
from tests.conftest import AUTH_HEADERS, make_settings


def _fake_verified_reg(cred_id: bytes = b"cred-1", pub_key: bytes = b"cose-key-1", sign_count: int = 1):
    return SimpleNamespace(
        credential_id=cred_id,
        credential_public_key=pub_key,
        sign_count=sign_count,
        aaguid="00000000-0000-0000-0000-000000000000",
    )


def _fake_verified_auth(new_sign_count: int = 2):
    return SimpleNamespace(new_sign_count=new_sign_count)


async def test_invite_webauthn_register_login_replay_and_last_passkey_guard(make_client, tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        session_cookie_secure=False,
        webauthn_rp_id="localhost",
        webauthn_origins="http://localhost:8000,http://testserver",
    )
    client, app = await make_client(settings=settings)

    # Admin creates a 15-min single-use invite
    inv_resp = await client.post(
        "/v1/admin/invites",
        headers=AUTH_HEADERS,
        json={"email": "alice@example.com", "display_name": "Alice", "role": "member"},
    )
    assert inv_resp.status_code == 201
    inv_token = inv_resp.json()["invite_token"]
    assert inv_resp.json()["invite_path"] == f"/ui#invite={inv_token}"

    # Plaintext invite token MUST NOT exist in SQLite
    raw_row = await app.state.db.fetchone(
        "SELECT token_hash FROM user_invites WHERE id = ?",
        (inv_resp.json()["invite"]["id"],),
    )
    assert raw_row["token_hash"] == hash_token(inv_token)
    assert raw_row["token_hash"] != inv_token

    # Inspect invite publicly
    info_resp = await client.get(f"/auth/invite/{inv_token}")
    assert info_resp.status_code == 200
    assert info_resp.json()["invite"]["email"] == "alice@example.com"

    # Begin WebAuthn registration
    opt_resp = await client.post(f"/auth/invite/{inv_token}/register/options", json={})
    assert opt_resp.status_code == 200
    reg_challenge = opt_resp.json()["options"]["challenge"]

    # Complete mocked WebAuthn registration
    with patch(
        "atrium.core.auth.verify_registration_response",
        return_value=_fake_verified_reg(cred_id=b"alice-cred-1", pub_key=b"alice-pk-1"),
    ):
        ver_resp = await client.post(
            f"/auth/invite/{inv_token}/register/verify",
            json={
                "challenge": reg_challenge,
                "device_name": "Alice MacBook",
                "credential": {"id": "YWxpY2UtY3JlZC0x", "type": "public-key", "response": {"transports": ["internal"]}},
            },
        )
    assert ver_resp.status_code == 200
    assert ver_resp.json()["user"]["email"] == "alice@example.com"
    assert ver_resp.json()["user"]["role"] == "member"
    assert settings.session_cookie_name in client.cookies

    # Replay of consumed invite MUST fail
    replay_inv = await client.get(f"/auth/invite/{inv_token}")
    assert replay_inv.status_code == 404

    # Check raw session token is hashed in SQLite
    raw_session = client.cookies[settings.session_cookie_name]
    ses_row = await app.state.db.fetchone(
        "SELECT token_hash FROM sessions WHERE id = ?",
        (ver_resp.json()["session_id"],),
    )
    assert ses_row["token_hash"] == hash_token(raw_session)
    assert ses_row["token_hash"] != raw_session

    # Member session cookie authenticates /auth/me & /v1/account/passkeys
    me = (await client.get("/auth/me")).json()
    assert me["authenticated"] is True
    assert me["user"]["email"] == "alice@example.com"
    assert me["user"]["auth_method"] == "session"

    # Non-admin member MUST receive 403 on /v1/admin/*
    assert (await client.get("/v1/admin/users")).status_code == 403
    assert (
        await client.post(
            "/v1/admin/invites",
            headers={"X-Atrium-CSRF": "1"},
            json={"email": "bob@example.com", "display_name": "Bob"},
        )
    ).status_code == 403

    # Non-admin /health MUST NOT expose host/GPU diagnostics
    h_member = (await client.get("/health")).json()
    assert h_member["authenticated"] is True
    assert h_member["role"] == "member"
    assert "host" not in h_member
    assert "loaded_models" not in h_member

    # Admin /health DOES expose host/GPU diagnostics
    h_admin = (await client.get("/health", headers=AUTH_HEADERS)).json()
    assert h_admin["role"] == "admin"
    assert "host" in h_admin and "loaded_models" in h_admin

    # CSRF guard: mutating cookie request without X-Atrium-CSRF: 1 MUST fail 403
    assert (await client.post("/v1/account/tokens", json={"name": "no-csrf"})).status_code == 403

    # CSRF guard: mismatched Origin MUST fail 403 even with X-Atrium-CSRF: 1
    assert (
        await client.post(
            "/v1/account/tokens",
            headers={"X-Atrium-CSRF": "1", "Origin": "https://evil.example"},
            json={"name": "bad-origin"},
        )
    ).status_code == 403

    # Valid CSRF + Origin succeeds
    ok_tok = await client.post(
        "/v1/account/tokens",
        headers={"X-Atrium-CSRF": "1", "Origin": "http://localhost:8000"},
        json={"name": "alice-agent", "scopes": ["mcp", "mail:read"]},
    )
    assert ok_tok.status_code == 201

    # /mcp MUST strictly reject session cookies (Bearer only!)
    r_mcp_cookie = await client.post(
        "/mcp",
        headers={
            "X-Atrium-CSRF": "1",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert r_mcp_cookie.status_code == 401

    # Cannot delete last remaining passkey (409)
    pks = (await client.get("/v1/account/passkeys")).json()["passkeys"]
    assert len(pks) == 1
    del_last = await client.delete(
        f"/v1/account/passkeys/{pks[0]['id']}",
        headers={"X-Atrium-CSRF": "1"},
    )
    assert del_last.status_code == 409

    # Logout revokes session cookie
    out_resp = await client.post("/auth/logout", headers={"X-Atrium-CSRF": "1"})
    assert out_resp.status_code == 200
    assert (await client.get("/v1/account/passkeys")).status_code == 401

    # Login via Passkey + challenge replay guard
    login_opt = (await client.post("/auth/login/options", json={"email": "alice@example.com"})).json()["options"]
    login_challenge = login_opt["challenge"]
    with patch("atrium.core.auth.verify_authentication_response", return_value=_fake_verified_auth(new_sign_count=5)):
        login_ok = await client.post(
            "/auth/login/verify",
            json={
                "challenge": login_challenge,
                "credential": {"id": "YWxpY2UtY3JlZC0x", "type": "public-key", "response": {}},
            },
        )
    assert login_ok.status_code == 200
    assert login_ok.json()["authenticated"] is True

    # Replaying the exact same login challenge MUST fail
    with patch("atrium.core.auth.verify_authentication_response", return_value=_fake_verified_auth(new_sign_count=6)):
        replay_login = await client.post(
            "/auth/login/verify",
            json={
                "challenge": login_challenge,
                "credential": {"id": "YWxpY2UtY3JlZC0x", "type": "public-key", "response": {}},
            },
        )
    assert replay_login.status_code == 400


async def test_expired_invite_rejected(make_client, tmp_path: Path) -> None:
    client, app = await make_client(settings=make_settings(tmp_path))
    inv, raw = await create_invite(
        app.state.db,
        email="late@example.com",
        display_name="Late",
        created_by=ADMIN_USER_ID,
    )
    past = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    await app.state.db.execute("UPDATE user_invites SET expires_at = ? WHERE id = ?", (past, inv["id"]))
    assert (await client.get(f"/auth/invite/{raw}")).status_code == 404


async def test_pat_hashing_scopes_revocation_and_bootstrap_compat(make_client, tmp_path: Path) -> None:
    client, app = await make_client(settings=make_settings(tmp_path))

    # Create a read-only mail PAT for usr_admin
    meta, raw_pat = await create_user_token(
        app.state.db,
        user_id=ADMIN_USER_ID,
        name="readonly-mail",
        scopes=["mail:read"],
    )
    row = await app.state.db.fetchone("SELECT token_hash FROM user_tokens WHERE id = ?", (meta["id"],))
    assert row["token_hash"] == hash_token(raw_pat)
    assert row["token_hash"] != raw_pat

    pat_headers = {"Authorization": f"Bearer {raw_pat}"}
    assert (await client.get("/v1/mail/summary", headers=pat_headers)).status_code == 200
    assert (
        await client.post(
            "/v1/mail/rules",
            headers=pat_headers,
            json={"match_type": "sender_domain", "pattern": "x.com", "category": "noise"},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/mcp",
            headers={**pat_headers, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
    ).status_code == 403

    # Mint MCP-scoped PAT -> works on /mcp
    _m2, mcp_pat = await create_user_token(
        app.state.db,
        user_id=ADMIN_USER_ID,
        name="mcp-client",
        scopes=["mcp"],
    )
    mcp_resp = await client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {mcp_pat}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert mcp_resp.status_code == 200
    assert len(json.loads(mcp_resp.text)["result"]["tools"]) > 0

    # Revoke read-only PAT -> 401 immediately
    rev = await client.delete(f"/v1/account/tokens/{meta['id']}", headers=AUTH_HEADERS)
    assert rev.status_code == 200
    assert (await client.get("/v1/mail/summary", headers=pat_headers)).status_code == 401

    # Legacy bootstrap token continues working as usr_admin
    me_boot = (await client.get("/auth/me", headers=AUTH_HEADERS)).json()
    assert me_boot["authenticated"] is True
    assert me_boot["user"]["user_id"] == ADMIN_USER_ID
    assert me_boot["user"]["auth_method"] == "bootstrap_token"


async def test_pat_cannot_self_escalate_or_bypass_non_mail_scopes(make_client, tmp_path: Path) -> None:
    client, app = await make_client(settings=make_settings(tmp_path))

    # Mint a mail:read-only PAT
    _meta, raw_pat = await create_user_token(
        app.state.db,
        user_id=ADMIN_USER_ID,
        name="mail-read-only",
        scopes=["mail:read"],
    )
    hdrs = {"Authorization": f"Bearer {raw_pat}"}

    # Fix #2: PAT MUST be blocked (403) from mutating /v1/account/* (no self-escalation)
    assert (
        await client.post(
            "/v1/account/tokens",
            headers=hdrs,
            json={"name": "escalated", "scopes": ["mcp", "mail:write", "chat", "approvals"]},
        )
    ).status_code == 403
    assert (await client.post("/v1/account/passkeys/options", headers=hdrs, json={})).status_code == 403
    assert (await client.delete("/v1/account/passkeys/any-id", headers=hdrs)).status_code == 403
    assert (await client.delete("/v1/account/tokens/any-id", headers=hdrs)).status_code == 403
    assert (await client.delete("/v1/account/sessions/any-id", headers=hdrs)).status_code == 403

    # Fix #3: mail:read-only PAT MUST get 403 on approvals, audit, jobs, conversations, and chat
    assert (await client.get("/v1/approvals", headers=hdrs)).status_code == 403
    assert (await client.post("/v1/approvals/x/approve", headers=hdrs)).status_code == 403
    assert (await client.post("/v1/approvals/x/reject", headers=hdrs)).status_code == 403
    assert (await client.get("/v1/audit", headers=hdrs)).status_code == 403
    assert (await client.get("/v1/jobs", headers=hdrs)).status_code == 403
    assert (await client.get("/v1/jobs/runs", headers=hdrs)).status_code == 403
    assert (await client.post("/v1/jobs/mail.triage/run", headers=hdrs, json={})).status_code == 403
    assert (await client.get("/v1/conversations", headers=hdrs)).status_code == 403
    assert (await client.get("/v1/conversations/x", headers=hdrs)).status_code == 403
    assert (await client.delete("/v1/conversations/x", headers=hdrs)).status_code == 403
    assert (await client.post("/v1/chat", headers=hdrs, json={"message": "hi"})).status_code == 403


async def test_invite_rollback_on_webauthn_failure_preserves_invite(make_client, tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        session_cookie_secure=False,
        webauthn_rp_id="localhost",
        webauthn_origins="http://localhost:8000,http://testserver",
    )
    client, app = await make_client(settings=settings)

    inv_resp = await client.post(
        "/v1/admin/invites",
        headers=AUTH_HEADERS,
        json={"email": "retry@example.com", "display_name": "Retry", "role": "member"},
    )
    inv_token = inv_resp.json()["invite_token"]
    inv_id = inv_resp.json()["invite"]["id"]

    opt1 = (await client.post(f"/auth/invite/{inv_token}/register/options", json={})).json()["options"]
    # Simulate transient WebAuthn verification failure (e.g. cancelled Touch ID)
    with patch("atrium.core.auth.verify_registration_response", side_effect=ValueError("cancelled")):
        fail_resp = await client.post(
            f"/auth/invite/{inv_token}/register/verify",
            json={"challenge": opt1["challenge"], "device_name": "Mac", "credential": {"id": "c1"}},
        )
    assert fail_resp.status_code == 400

    # Fix #4: Invite MUST remain unconsumed and usable on retry!
    inv_row = await app.state.db.fetchone("SELECT consumed_at FROM user_invites WHERE id = ?", (inv_id,))
    assert inv_row["consumed_at"] is None
    assert (await client.get(f"/auth/invite/{inv_token}")).status_code == 200

    # Retry succeeds cleanly
    opt2 = (await client.post(f"/auth/invite/{inv_token}/register/options", json={})).json()["options"]
    with patch(
        "atrium.core.auth.verify_registration_response",
        return_value=_fake_verified_reg(cred_id=b"retry-cred", pub_key=b"retry-pk"),
    ):
        ok_resp = await client.post(
            f"/auth/invite/{inv_token}/register/verify",
            json={"challenge": opt2["challenge"], "device_name": "Mac", "credential": {"id": "cmV0cnktY3JlZA"}},
        )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["user"]["email"] == "retry@example.com"
