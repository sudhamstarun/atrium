"""Passkey (WebAuthn), invite onboarding, session, PAT, and admin user management endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from atrium.core.approvals import record_audit
from atrium.core.auth import (
    AuthError,
    AuthForbiddenError,
    AuthPrincipal,
    ChallengeInvalidError,
    InviteInvalidError,
    LastPasskeyError,
    UserRole,
    build_authentication_options,
    build_registration_options,
    consume_invite_atomic,
    create_invite,
    create_session,
    create_user_token,
    delete_passkey,
    get_valid_invite,
    list_passkeys,
    list_sessions,
    list_user_tokens,
    list_users,
    parse_origins,
    require_admin,
    require_principal,
    revoke_session,
    revoke_session_by_token,
    revoke_user_token,
    set_user_active,
    verify_and_store_passkey,
    verify_passkey_login,
)
from atrium.core.db import new_id, utc_now_iso

router = APIRouter(tags=["auth"])


def _set_session_cookie(response: Response, settings: Any, raw_token: str) -> None:
    max_age = int(settings.session_ttl_days) * 86400
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        max_age=max_age,
        httponly=True,
        secure=bool(settings.session_cookie_secure),
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response: Response, settings: Any) -> None:
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        secure=bool(settings.session_cookie_secure),
        samesite="lax",
    )


def _req_principal() -> AuthPrincipal:
    try:
        return require_principal()
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _req_admin() -> AuthPrincipal:
    principal = _req_principal()
    try:
        return require_admin(principal)
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _req_account_mutation_principal() -> AuthPrincipal:
    """Block PATs from mutating account security state (passkeys, tokens, sessions)."""
    principal = _req_principal()
    if principal.auth_method == "pat":
        raise HTTPException(
            status_code=403,
            detail="Personal access tokens cannot manage passkeys, tokens, or sessions.",
        )
    return principal


class LoginOptionsRequest(BaseModel):
    email: str | None = None


class LoginVerifyRequest(BaseModel):
    credential: dict[str, Any]
    challenge: str


class InviteRegisterOptionsRequest(BaseModel):
    pass


class InviteRegisterVerifyRequest(BaseModel):
    credential: dict[str, Any]
    challenge: str
    device_name: str = "Passkey"


class AddPasskeyVerifyRequest(BaseModel):
    credential: dict[str, Any]
    challenge: str
    device_name: str = "Passkey"


class CreateTokenRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(default_factory=lambda: ["mcp", "mail:read", "chat"])
    expires_days: int | None = Field(default=None, ge=1, le=3650)


class CreateInviteRequest(BaseModel):
    email: str
    display_name: str = ""
    slug: str | None = None
    role: UserRole = "member"
    target_user_id: str | None = None


# ---------- Public /auth/* ----------


@router.get("/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    principal: AuthPrincipal | None = getattr(request.state, "principal", None)
    if principal is None:
        return {"authenticated": False, "user": None}
    return {
        "authenticated": True,
        "user": principal.to_public_dict(),
        "session_id": principal.session_id,
    }


@router.post("/auth/login/options")
async def login_options(request: Request, body: LoginOptionsRequest | None = None) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    options = await build_authentication_options(
        db,
        rp_id=settings.webauthn_rp_id,
        email=body.email if body else None,
        ttl_seconds=settings.webauthn_challenge_ttl_seconds,
    )
    return {"options": options}


@router.post("/auth/login/verify")
async def login_verify(request: Request, response: Response, body: LoginVerifyRequest) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    origins = parse_origins(settings.webauthn_origins)
    try:
        user_row = await verify_passkey_login(
            db,
            credential=body.credential,
            challenge_b64=body.challenge,
            rp_id=settings.webauthn_rp_id,
            expected_origins=origins,
        )
    except ChallengeInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Passkey verification failed: {exc}") from exc

    session, raw_cookie = await create_session(
        db,
        user_id=user_row["id"],
        user_agent=request.headers.get("user-agent"),
        ttl_days=settings.session_ttl_days,
    )
    _set_session_cookie(response, settings, raw_cookie)
    await record_audit(
        db,
        user_id=user_row["id"],
        actor=f"passkey:{user_row['slug']}",
        module="auth",
        action="auth.login",
        target_type="session",
        target_id=session["id"],
        status="ok",
    )
    return {
        "authenticated": True,
        "user": {
            "user_id": user_row["id"],
            "slug": user_row["slug"],
            "email": user_row["email"],
            "display_name": user_row["display_name"],
            "role": user_row["role"],
        },
        "session_id": session["id"],
    }


@router.get("/auth/invite/{token}")
async def inspect_invite(request: Request, token: str) -> dict[str, Any]:
    db = request.app.state.db
    try:
        invite = await get_valid_invite(db, token)
    except InviteInvalidError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "invite": {
            "email": invite["email"],
            "slug": invite["slug"],
            "display_name": invite["display_name"],
            "role": invite["role"],
            "is_recovery": bool(invite.get("target_user_id")),
            "expires_at": invite["expires_at"],
        }
    }


@router.post("/auth/invite/{token}/register/options")
async def invite_register_options(
    request: Request,
    token: str,
    _body: InviteRegisterOptionsRequest | None = None,
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    try:
        invite = await get_valid_invite(db, token)
    except InviteInvalidError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    pending_user_id = invite.get("target_user_id") or f"usr_{new_id()[:12]}"
    options = await build_registration_options(
        db,
        rp_id=settings.webauthn_rp_id,
        rp_name=settings.webauthn_rp_name,
        user_id=pending_user_id,
        user_email=invite["email"],
        display_name=invite["display_name"],
        invite_id=invite["id"],
        persist_user_id=bool(invite.get("target_user_id")),
        exclude_existing=bool(invite.get("target_user_id")),
        ttl_seconds=settings.webauthn_challenge_ttl_seconds,
    )
    return {"options": options, "user_id": pending_user_id}


@router.post("/auth/invite/{token}/register/verify")
async def invite_register_verify(
    request: Request,
    response: Response,
    token: str,
    body: InviteRegisterVerifyRequest,
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    origins = parse_origins(settings.webauthn_origins)
    try:
        invite = await get_valid_invite(db, token)
    except InviteInvalidError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Atomically consume the invite BEFORE writing passkey/user so replays always fail.
    consumed = await consume_invite_atomic(db, invite["id"])
    if not consumed:
        raise HTTPException(status_code=409, detail="Invite link has already been used.")

    ch_row = await db.fetchone(
        "SELECT * FROM webauthn_challenges WHERE challenge = ? AND purpose = 'register' AND invite_id = ?",
        (body.challenge, invite["id"]),
    )
    if ch_row is None:
        raise HTTPException(status_code=400, detail="Registration challenge not found for invite.")

    is_recovery = bool(invite.get("target_user_id"))
    user_id = str(invite["target_user_id"] or ch_row["user_id"] or f"usr_{new_id()[:12]}")

    if not is_recovery:
        now = utc_now_iso()
        await db.execute(
            """
            INSERT INTO users (id, slug, email, display_name, role, active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (user_id, invite["slug"], invite["email"], invite["display_name"], invite["role"], now),
        )

    try:
        passkey = await verify_and_store_passkey(
            db,
            credential=body.credential,
            challenge_b64=body.challenge,
            rp_id=settings.webauthn_rp_id,
            expected_origins=origins,
            user_id=user_id,
            device_name=body.device_name,
            invite_id=invite["id"],
        )
    except Exception as exc:
        if not is_recovery:
            await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await db.execute(
            "UPDATE user_invites SET consumed_at = NULL WHERE id = ?",
            (invite["id"],),
        )
        raise HTTPException(status_code=400, detail=f"Passkey registration failed: {exc}") from exc

    user_row = await db.fetchone("SELECT * FROM users WHERE id = ?", (user_id,))
    assert user_row is not None
    session, raw_cookie = await create_session(
        db,
        user_id=user_id,
        user_agent=request.headers.get("user-agent"),
        ttl_days=settings.session_ttl_days,
    )
    _set_session_cookie(response, settings, raw_cookie)
    await record_audit(
        db,
        user_id=user_id,
        actor=f"invite:{user_row['slug']}",
        module="auth",
        action="auth.passkey_recovered" if is_recovery else "auth.user_registered",
        target_type="passkey",
        target_id=passkey["id"],
        status="ok",
    )
    return {
        "authenticated": True,
        "user": {
            "user_id": user_row["id"],
            "slug": user_row["slug"],
            "email": user_row["email"],
            "display_name": user_row["display_name"],
            "role": user_row["role"],
        },
        "passkey": passkey,
        "session_id": session["id"],
    }


@router.post("/auth/logout")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    raw_cookie = request.cookies.get(settings.session_cookie_name)
    if raw_cookie:
        await revoke_session_by_token(db, raw_cookie)
    _clear_session_cookie(response, settings)
    return {"logged_out": True}


# ---------- Authenticated /v1/account/* ----------


@router.get("/v1/account/passkeys")
async def account_list_passkeys(request: Request) -> dict[str, Any]:
    principal = _req_principal()
    return {"passkeys": await list_passkeys(request.app.state.db, principal.user_id)}


@router.post("/v1/account/passkeys/options")
async def account_add_passkey_options(request: Request) -> dict[str, Any]:
    principal = _req_account_mutation_principal()
    settings = request.app.state.settings
    options = await build_registration_options(
        request.app.state.db,
        rp_id=settings.webauthn_rp_id,
        rp_name=settings.webauthn_rp_name,
        user_id=principal.user_id,
        user_email=principal.email,
        display_name=principal.display_name,
        exclude_existing=True,
        ttl_seconds=settings.webauthn_challenge_ttl_seconds,
    )
    return {"options": options}


@router.post("/v1/account/passkeys/verify", status_code=201)
async def account_add_passkey_verify(request: Request, body: AddPasskeyVerifyRequest) -> dict[str, Any]:
    principal = _req_account_mutation_principal()
    settings = request.app.state.settings
    db = request.app.state.db
    try:
        passkey = await verify_and_store_passkey(
            db,
            credential=body.credential,
            challenge_b64=body.challenge,
            rp_id=settings.webauthn_rp_id,
            expected_origins=parse_origins(settings.webauthn_origins),
            user_id=principal.user_id,
            device_name=body.device_name,
        )
    except ChallengeInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Passkey registration failed: {exc}") from exc

    await record_audit(
        db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="auth.passkey_added",
        target_type="passkey",
        target_id=passkey["id"],
        status="ok",
    )
    return {"passkey": passkey}


@router.delete("/v1/account/passkeys/{passkey_id}")
async def account_delete_passkey(request: Request, passkey_id: str) -> dict[str, Any]:
    principal = _req_account_mutation_principal()
    db = request.app.state.db
    try:
        deleted = await delete_passkey(db, user_id=principal.user_id, passkey_id=passkey_id)
    except LastPasskeyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Passkey not found.")
    await record_audit(
        db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="auth.passkey_deleted",
        target_type="passkey",
        target_id=passkey_id,
        status="ok",
    )
    return {"deleted": True, "id": passkey_id}


@router.get("/v1/account/tokens")
async def account_list_tokens(request: Request) -> dict[str, Any]:
    principal = _req_principal()
    return {"tokens": await list_user_tokens(request.app.state.db, principal.user_id)}


@router.post("/v1/account/tokens", status_code=201)
async def account_create_token(request: Request, body: CreateTokenRequest) -> dict[str, Any]:
    principal = _req_account_mutation_principal()
    db = request.app.state.db
    try:
        token_meta, raw_token = await create_user_token(
            db,
            user_id=principal.user_id,
            name=body.name,
            scopes=body.scopes,
            expires_days=body.expires_days,
        )
    except AuthForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await record_audit(
        db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="auth.token_created",
        target_type="user_token",
        target_id=token_meta["id"],
        status="ok",
        detail={"name": token_meta["name"], "scopes": token_meta["scopes"]},
    )
    return {"token": token_meta, "secret": raw_token}


@router.delete("/v1/account/tokens/{token_id}")
async def account_revoke_token(request: Request, token_id: str) -> dict[str, Any]:
    principal = _req_account_mutation_principal()
    db = request.app.state.db
    revoked = await revoke_user_token(db, user_id=principal.user_id, token_id=token_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="Token not found or already revoked.")
    await record_audit(
        db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="auth.token_revoked",
        target_type="user_token",
        target_id=token_id,
        status="ok",
    )
    return {"revoked": True, "id": token_id}


@router.get("/v1/account/sessions")
async def account_list_sessions(request: Request) -> dict[str, Any]:
    principal = _req_principal()
    sessions = await list_sessions(request.app.state.db, principal.user_id)
    return {"sessions": sessions, "current_session_id": principal.session_id}


@router.delete("/v1/account/sessions/{session_id}")
async def account_revoke_session(request: Request, session_id: str) -> dict[str, Any]:
    principal = _req_account_mutation_principal()
    revoked = await revoke_session(
        request.app.state.db,
        user_id=principal.user_id,
        session_id=session_id,
    )
    if not revoked:
        raise HTTPException(status_code=404, detail="Session not found or already revoked.")
    return {"revoked": True, "id": session_id}


# ---------- Admin-Only /v1/admin/* ----------


@router.get("/v1/admin/users")
async def admin_list_users(request: Request) -> dict[str, Any]:
    _req_admin()
    return {"users": await list_users(request.app.state.db)}


@router.post("/v1/admin/invites", status_code=201)
async def admin_create_invite(request: Request, body: CreateInviteRequest) -> dict[str, Any]:
    principal = _req_admin()
    db = request.app.state.db
    settings = request.app.state.settings
    try:
        invite, raw_token = await create_invite(
            db,
            email=body.email,
            display_name=body.display_name,
            slug=body.slug,
            role=body.role,
            target_user_id=body.target_user_id,
            created_by=principal.user_id,
            ttl_minutes=settings.invite_ttl_minutes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await record_audit(
        db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="admin.invite_created",
        target_type="user_invite",
        target_id=invite["id"],
        status="ok",
        detail={"email": invite["email"], "role": invite["role"], "is_recovery": bool(invite["target_user_id"])},
    )
    return {
        "invite": invite,
        "invite_token": raw_token,
        "invite_path": f"/ui#invite={raw_token}",
    }


@router.post("/v1/admin/users/{user_id}/disable")
async def admin_disable_user(request: Request, user_id: str) -> dict[str, Any]:
    principal = _req_admin()
    if user_id == principal.user_id:
        raise HTTPException(status_code=422, detail="Cannot disable your own active admin account.")
    updated = await set_user_active(request.app.state.db, user_id, active=False)
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found.")
    await record_audit(
        request.app.state.db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="admin.user_disabled",
        target_type="user",
        target_id=user_id,
        status="ok",
    )
    return {"user": updated}


@router.post("/v1/admin/users/{user_id}/enable")
async def admin_enable_user(request: Request, user_id: str) -> dict[str, Any]:
    principal = _req_admin()
    updated = await set_user_active(request.app.state.db, user_id, active=True)
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found.")
    await record_audit(
        request.app.state.db,
        user_id=principal.user_id,
        actor=principal.actor,
        module="auth",
        action="admin.user_enabled",
        target_type="user",
        target_id=user_id,
        status="ok",
    )
    return {"user": updated}
