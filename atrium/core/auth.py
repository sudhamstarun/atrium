"""Multi-user authentication core: AuthPrincipal, ContextVar, Passkeys, sessions, invites, and PATs."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from atrium.core.db import Database, new_id, utc_now_iso

ADMIN_USER_ID = "usr_admin"
ADMIN_DEFAULT_SLUG = "admin"

ALL_ADMIN_SCOPES: frozenset[str] = frozenset({"*"})
DEFAULT_MEMBER_SCOPES: frozenset[str] = frozenset(
    {"chat", "mail:read", "mail:write", "tasks:read", "tasks:write", "jobs", "approvals", "audit"}
)
VALID_SCOPES: tuple[str, ...] = (
    "*",
    "admin",
    "mcp",
    "mail:read",
    "mail:write",
    "tasks:read",
    "tasks:write",
    "chat",
    "jobs",
    "approvals",
    "audit",
)

UserRole = Literal["admin", "member"]
_SLUG_RE = re.compile(r"[^a-z0-9-]+")


class AuthError(RuntimeError):
    """Base authentication/authorization domain error."""


class AuthForbiddenError(AuthError):
    """Raised when a principal lacks required role or scope."""


class InviteInvalidError(AuthError):
    """Raised when an invite token is missing, expired, or already consumed."""


class ChallengeInvalidError(AuthError):
    """Raised when a WebAuthn challenge is missing, expired, or already consumed."""


class LastPasskeyError(AuthError):
    """Raised when attempting to delete a user's last remaining passkey."""


@dataclass(frozen=True)
class AuthPrincipal:
    """Authenticated user identity bound per-request via `current_principal` ContextVar."""

    user_id: str
    slug: str
    email: str
    display_name: str
    role: UserRole
    scopes: frozenset[str]
    auth_method: str
    actor: str
    session_id: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def has_scope(self, scope: str) -> bool:
        return "*" in self.scopes or scope in self.scopes

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "slug": self.slug,
            "email": self.email,
            "display_name": self.display_name,
            "role": self.role,
            "scopes": sorted(self.scopes),
            "auth_method": self.auth_method,
        }


current_principal: ContextVar[AuthPrincipal | None] = ContextVar(
    "atrium_current_principal",
    default=None,
)


def hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a raw secret token (never store raw tokens in SQLite)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_opaque_token(prefix: str = "atr_") -> str:
    """Generate a 256-bit URL-safe opaque token."""
    return f"{prefix}{secrets.token_urlsafe(32)}"


def parse_origins(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        cleaned = item.strip().rstrip("/")
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def normalize_slug(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")
    if not cleaned:
        raise ValueError("User slug must contain at least one letter or digit.")
    return cleaned[:40]


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_expired(expires_at: str | None, now: datetime | None = None) -> bool:
    if not expires_at:
        return False
    exp_dt = _parse_iso(expires_at)
    if exp_dt is None:
        return True
    ref = now or datetime.now(timezone.utc)
    return exp_dt <= ref


def get_current_principal() -> AuthPrincipal | None:
    return current_principal.get()


def require_principal() -> AuthPrincipal:
    principal = current_principal.get()
    if principal is None:
        raise AuthError("No authenticated principal bound in request context.")
    return principal


def require_admin(principal: AuthPrincipal | None = None) -> AuthPrincipal:
    p = principal or require_principal()
    if p.role != "admin" or not (p.has_scope("admin") or p.has_scope("*")):
        raise AuthForbiddenError("Administrator privileges required.")
    return p


def require_scope(scope: str, principal: AuthPrincipal | None = None) -> AuthPrincipal:
    p = principal or require_principal()
    if not p.has_scope(scope):
        raise AuthForbiddenError(f"Token lacks required scope: {scope!r}.")
    return p


def principal_from_user_row(
    row: dict[str, Any],
    *,
    scopes: frozenset[str],
    auth_method: str,
    actor: str | None = None,
    session_id: str | None = None,
) -> AuthPrincipal:
    role: UserRole = "admin" if row["role"] == "admin" else "member"
    return AuthPrincipal(
        user_id=row["id"],
        slug=row["slug"],
        email=row["email"],
        display_name=row["display_name"],
        role=role,
        scopes=scopes,
        auth_method=auth_method,
        actor=actor or f"{auth_method}:{row['slug']}",
        session_id=session_id,
    )


async def sync_admin_user_from_settings(db: Database, settings: Any) -> dict[str, Any]:
    """Ensure the seeded `usr_admin` row exists and reflects configured admin metadata."""
    email = (getattr(settings, "admin_email", "") or "admin@example.com").strip().lower()
    display_name = (getattr(settings, "admin_display_name", "") or "Admin").strip()
    existing = await db.fetchone("SELECT * FROM users WHERE id = ?", (ADMIN_USER_ID,))
    if existing is None:
        await db.execute(
            """
            INSERT INTO users (id, slug, email, display_name, role, active, created_at)
            VALUES (?, ?, ?, ?, 'admin', 1, ?)
            """,
            (ADMIN_USER_ID, ADMIN_DEFAULT_SLUG, email, display_name, utc_now_iso()),
        )
    elif existing["email"] != email or existing["display_name"] != display_name:
        # Update only if no other user already claims that email.
        conflict = await db.fetchone(
            "SELECT id FROM users WHERE email = ? AND id != ?",
            (email, ADMIN_USER_ID),
        )
        if conflict is None:
            await db.execute(
                "UPDATE users SET email = ?, display_name = ? WHERE id = ?",
                (email, display_name, ADMIN_USER_ID),
            )
    row = await db.fetchone("SELECT * FROM users WHERE id = ?", (ADMIN_USER_ID,))
    assert row is not None
    return row


async def get_admin_bootstrap_principal(db: Database) -> AuthPrincipal:
    """Resolve the legacy 1Password `Atrium API` bootstrap token to `usr_admin` with full scopes."""
    row = await db.fetchone("SELECT * FROM users WHERE id = ? AND active = 1", (ADMIN_USER_ID,))
    if row is not None:
        return principal_from_user_row(
            row,
            scopes=ALL_ADMIN_SCOPES,
            auth_method="bootstrap_token",
            actor="token:bootstrap",
        )
    return AuthPrincipal(
        user_id=ADMIN_USER_ID,
        slug=ADMIN_DEFAULT_SLUG,
        email="admin@example.com",
        display_name="Admin",
        role="admin",
        scopes=ALL_ADMIN_SCOPES,
        auth_method="bootstrap_token",
        actor="token:bootstrap",
    )


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["active"] = bool(out.get("active"))
    return out


async def list_users(db: Database) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT u.*,
               (SELECT COUNT(*) FROM passkeys p WHERE p.user_id = u.id) AS passkey_count,
               (SELECT COUNT(*) FROM user_tokens t WHERE t.user_id = u.id AND t.revoked_at IS NULL) AS active_token_count,
               (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.revoked_at IS NULL) AS active_session_count
        FROM users u
        ORDER BY CASE WHEN u.role = 'admin' THEN 0 ELSE 1 END, u.created_at ASC
        """
    )
    return [_public_user(r) for r in rows]


async def get_user_by_id(db: Database, user_id: str) -> dict[str, Any] | None:
    row = await db.fetchone("SELECT * FROM users WHERE id = ?", (user_id,))
    return _public_user(row) if row is not None else None


async def get_user_by_email(db: Database, email: str) -> dict[str, Any] | None:
    row = await db.fetchone("SELECT * FROM users WHERE lower(email) = ?", (email.strip().lower(),))
    return _public_user(row) if row is not None else None


async def set_user_active(db: Database, user_id: str, *, active: bool) -> dict[str, Any] | None:
    existing = await db.fetchone("SELECT * FROM users WHERE id = ?", (user_id,))
    if existing is None:
        return None
    await db.execute("UPDATE users SET active = ? WHERE id = ?", (1 if active else 0, user_id))
    if not active:
        now = utc_now_iso()
        await db.execute(
            "UPDATE sessions SET revoked_at = COALESCE(revoked_at, ?) WHERE user_id = ?",
            (now, user_id),
        )
    return await get_user_by_id(db, user_id)


# ---------- Invites (new user onboarding & lost-device recovery) ----------


async def create_invite(
    db: Database,
    *,
    email: str,
    display_name: str,
    slug: str | None = None,
    role: UserRole = "member",
    target_user_id: str | None = None,
    created_by: str | None = None,
    ttl_minutes: int = 15,
) -> tuple[dict[str, Any], str]:
    """Create a single-use hashed invite link (returns `(invite_dict, raw_token)`)."""
    norm_email = (email or "").strip().lower()
    if "@" not in norm_email:
        raise ValueError("A valid email address is required.")

    if target_user_id:
        target = await db.fetchone("SELECT * FROM users WHERE id = ?", (target_user_id,))
        if target is None:
            raise ValueError(f"Target user {target_user_id!r} not found.")
        norm_email = target["email"]
        norm_slug = target["slug"]
        clean_name = target["display_name"]
        effective_role: UserRole = "admin" if target["role"] == "admin" else "member"
    else:
        existing_user = await get_user_by_email(db, norm_email)
        if existing_user is not None:
            raise ValueError(f"User with email {norm_email!r} already exists. Use recovery invite instead.")
        derived_slug = slug or norm_email.split("@", 1)[0]
        norm_slug = normalize_slug(derived_slug)
        if await db.fetchone("SELECT id FROM users WHERE slug = ?", (norm_slug,)):
            raise ValueError(f"User slug {norm_slug!r} is already taken.")
        clean_name = (display_name or norm_slug).strip()
        effective_role = role

    raw_token = generate_opaque_token(prefix="inv_")
    token_hash = hash_token(raw_token)
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(minutes=ttl_minutes)).isoformat()
    invite_id = new_id()

    await db.execute(
        """
        INSERT INTO user_invites (
            id, token_hash, email, slug, display_name, role,
            target_user_id, created_by, expires_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            invite_id,
            token_hash,
            norm_email,
            norm_slug,
            clean_name,
            effective_role,
            target_user_id,
            created_by,
            expires_at,
            now.isoformat(),
        ),
    )
    row = await db.fetchone(
        "SELECT id, email, slug, display_name, role, target_user_id, created_by, expires_at, consumed_at, created_at "
        "FROM user_invites WHERE id = ?",
        (invite_id,),
    )
    assert row is not None
    return dict(row), raw_token


async def get_valid_invite(db: Database, raw_token: str) -> dict[str, Any]:
    """Look up an unconsumed, unexpired invite by raw token."""
    token_hash = hash_token((raw_token or "").strip())
    row = await db.fetchone("SELECT * FROM user_invites WHERE token_hash = ?", (token_hash,))
    if row is None:
        raise InviteInvalidError("Invite link is invalid.")
    if row.get("consumed_at"):
        raise InviteInvalidError("Invite link has already been used.")
    if _is_expired(row.get("expires_at")):
        raise InviteInvalidError("Invite link has expired.")
    return dict(row)


async def consume_invite_atomic(db: Database, invite_id: str) -> bool:
    now = utc_now_iso()
    cursor = await db.execute(
        """
        UPDATE user_invites
        SET consumed_at = ?
        WHERE id = ? AND consumed_at IS NULL
        """,
        (now, invite_id),
    )
    return (cursor.rowcount or 0) == 1


# ---------- WebAuthn Challenges & Passkeys ----------


async def create_challenge(
    db: Database,
    *,
    challenge_bytes: bytes,
    purpose: Literal["register", "login"],
    user_id: str | None = None,
    invite_id: str | None = None,
    ttl_seconds: int = 300,
) -> str:
    b64 = bytes_to_base64url(challenge_bytes)
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
    await db.execute(
        """
        INSERT INTO webauthn_challenges (id, challenge, purpose, user_id, invite_id, expires_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (new_id(), b64, purpose, user_id, invite_id, expires_at, now.isoformat()),
    )
    return b64


async def consume_challenge_atomic(
    db: Database,
    *,
    challenge_b64: str,
    purpose: Literal["register", "login"],
    invite_id: str | None = None,
) -> dict[str, Any]:
    row = await db.fetchone(
        "SELECT * FROM webauthn_challenges WHERE challenge = ? AND purpose = ?",
        (challenge_b64, purpose),
    )
    if row is None:
        raise ChallengeInvalidError("Challenge not found.")
    if row.get("consumed_at"):
        raise ChallengeInvalidError("Challenge has already been used.")
    if _is_expired(row.get("expires_at")):
        raise ChallengeInvalidError("Challenge has expired.")
    if invite_id is not None and row.get("invite_id") != invite_id:
        raise ChallengeInvalidError("Challenge does not match invite.")

    cursor = await db.execute(
        """
        UPDATE webauthn_challenges
        SET consumed_at = ?
        WHERE id = ? AND consumed_at IS NULL
        """,
        (utc_now_iso(), row["id"]),
    )
    if (cursor.rowcount or 0) != 1:
        raise ChallengeInvalidError("Challenge has already been used.")
    return dict(row)


async def list_passkeys(db: Database, user_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT id, user_id, credential_id, device_name, aaguid, created_at, last_used_at, sign_count
        FROM passkeys
        WHERE user_id = ?
        ORDER BY created_at DESC
        """,
        (user_id,),
    )
    return [dict(r) for r in rows]


async def delete_passkey(db: Database, *, user_id: str, passkey_id: str) -> bool:
    existing = await db.fetchone(
        "SELECT id FROM passkeys WHERE id = ? AND user_id = ?",
        (passkey_id, user_id),
    )
    if existing is None:
        return False
    count_row = await db.fetchone(
        "SELECT COUNT(*) AS cnt FROM passkeys WHERE user_id = ?",
        (user_id,),
    )
    if int((count_row or {}).get("cnt") or 0) <= 1:
        raise LastPasskeyError("Cannot delete your last passkey. Add another device first.")
    cursor = await db.execute(
        "DELETE FROM passkeys WHERE id = ? AND user_id = ?",
        (passkey_id, user_id),
    )
    return (cursor.rowcount or 0) == 1


async def build_registration_options(
    db: Database,
    *,
    rp_id: str,
    rp_name: str,
    user_id: str,
    user_email: str,
    display_name: str,
    invite_id: str | None = None,
    persist_user_id: bool = True,
    exclude_existing: bool = True,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    exclude_creds: list[PublicKeyCredentialDescriptor] = []
    if exclude_existing:
        existing_rows = await db.fetchall(
            "SELECT credential_id FROM passkeys WHERE user_id = ?",
            (user_id,),
        )
        for row in existing_rows:
            try:
                exclude_creds.append(
                    PublicKeyCredentialDescriptor(id=base64url_to_bytes(row["credential_id"]))
                )
            except Exception:
                continue

    opts = generate_registration_options(
        rp_id=rp_id,
        rp_name=rp_name,
        user_id=user_id.encode("utf-8"),
        user_name=user_email,
        user_display_name=display_name,
        exclude_credentials=exclude_creds or None,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
    )
    await create_challenge(
        db,
        challenge_bytes=opts.challenge,
        purpose="register",
        user_id=user_id if persist_user_id else None,
        invite_id=invite_id,
        ttl_seconds=ttl_seconds,
    )
    return json.loads(options_to_json(opts))


async def verify_and_store_passkey(
    db: Database,
    *,
    credential: dict[str, Any],
    challenge_b64: str,
    rp_id: str,
    expected_origins: list[str],
    user_id: str,
    device_name: str = "Passkey",
    invite_id: str | None = None,
) -> dict[str, Any]:
    await consume_challenge_atomic(
        db,
        challenge_b64=challenge_b64,
        purpose="register",
        invite_id=invite_id,
    )
    verified = verify_registration_response(
        credential=credential,
        expected_challenge=base64url_to_bytes(challenge_b64),
        expected_rp_id=rp_id,
        expected_origin=expected_origins,
    )
    cred_id_b64 = bytes_to_base64url(verified.credential_id)
    transports = None
    resp_obj = credential.get("response") if isinstance(credential, dict) else None
    if isinstance(resp_obj, dict) and isinstance(resp_obj.get("transports"), list):
        transports = json.dumps(resp_obj["transports"])

    passkey_id = new_id()
    now = utc_now_iso()
    await db.execute(
        """
        INSERT INTO passkeys (
            id, user_id, credential_id, public_key, sign_count,
            transports_json, device_name, aaguid, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            passkey_id,
            user_id,
            cred_id_b64,
            bytes(verified.credential_public_key),
            int(verified.sign_count or 0),
            transports,
            (device_name or "Passkey").strip()[:80] or "Passkey",
            str(verified.aaguid) if getattr(verified, "aaguid", None) else None,
            now,
        ),
    )
    row = await db.fetchone(
        "SELECT id, user_id, credential_id, device_name, aaguid, created_at, last_used_at, sign_count "
        "FROM passkeys WHERE id = ?",
        (passkey_id,),
    )
    assert row is not None
    return dict(row)


async def build_authentication_options(
    db: Database,
    *,
    rp_id: str,
    email: str | None = None,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    allow_creds: list[PublicKeyCredentialDescriptor] | None = None
    target_user_id: str | None = None
    if email and email.strip():
        user = await get_user_by_email(db, email)
        if user is not None and user["active"]:
            target_user_id = user["id"]
            rows = await db.fetchall(
                "SELECT credential_id FROM passkeys WHERE user_id = ?",
                (user["id"],),
            )
            creds: list[PublicKeyCredentialDescriptor] = []
            for row in rows:
                try:
                    creds.append(
                        PublicKeyCredentialDescriptor(id=base64url_to_bytes(row["credential_id"]))
                    )
                except Exception:
                    continue
            if creds:
                allow_creds = creds

    opts = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=allow_creds,
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    await create_challenge(
        db,
        challenge_bytes=opts.challenge,
        purpose="login",
        user_id=target_user_id,
        ttl_seconds=ttl_seconds,
    )
    return json.loads(options_to_json(opts))


async def verify_passkey_login(
    db: Database,
    *,
    credential: dict[str, Any],
    challenge_b64: str,
    rp_id: str,
    expected_origins: list[str],
) -> dict[str, Any]:
    await consume_challenge_atomic(
        db,
        challenge_b64=challenge_b64,
        purpose="login",
    )
    raw_cred_id = str(credential.get("id") or credential.get("rawId") or "").strip()
    if not raw_cred_id:
        raise AuthError("Missing passkey credential id.")
    pk_row = await db.fetchone(
        "SELECT * FROM passkeys WHERE credential_id = ?",
        (raw_cred_id,),
    )
    if pk_row is None:
        raise AuthError("Unknown passkey credential.")
    user_row = await db.fetchone(
        "SELECT * FROM users WHERE id = ? AND active = 1",
        (pk_row["user_id"],),
    )
    if user_row is None:
        raise AuthError("User account is disabled or missing.")

    verified = verify_authentication_response(
        credential=credential,
        expected_challenge=base64url_to_bytes(challenge_b64),
        expected_rp_id=rp_id,
        expected_origin=expected_origins,
        credential_public_key=bytes(pk_row["public_key"]),
        credential_current_sign_count=int(pk_row["sign_count"] or 0),
    )
    await db.execute(
        "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
        (int(verified.new_sign_count or 0), utc_now_iso(), pk_row["id"]),
    )
    return dict(user_row)


# ---------- Sessions (HttpOnly opaque cookies, SHA-256 hashed in SQLite) ----------


async def create_session(
    db: Database,
    *,
    user_id: str,
    user_agent: str | None = None,
    ttl_days: int = 30,
) -> tuple[dict[str, Any], str]:
    raw_token = generate_opaque_token(prefix="ses_")
    token_hash = hash_token(raw_token)
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(days=ttl_days)).isoformat()
    session_id = new_id()
    ua = (user_agent or "").strip()[:240] or None
    await db.execute(
        """
        INSERT INTO sessions (id, user_id, token_hash, user_agent, created_at, last_seen_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (session_id, user_id, token_hash, ua, now.isoformat(), now.isoformat(), expires_at),
    )
    row = await db.fetchone(
        "SELECT id, user_id, user_agent, created_at, last_seen_at, expires_at, revoked_at FROM sessions WHERE id = ?",
        (session_id,),
    )
    assert row is not None
    return dict(row), raw_token


async def lookup_session(db: Database, raw_token: str) -> AuthPrincipal | None:
    if not raw_token or not raw_token.strip():
        return None
    token_hash = hash_token(raw_token.strip())
    row = await db.fetchone(
        """
        SELECT s.id AS session_id, s.expires_at, s.revoked_at,
               u.id, u.slug, u.email, u.display_name, u.role, u.active
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ?
        """,
        (token_hash,),
    )
    if row is None or row["revoked_at"] or not row["active"] or _is_expired(row["expires_at"]):
        return None

    await db.execute(
        "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
        (utc_now_iso(), row["session_id"]),
    )
    scopes = ALL_ADMIN_SCOPES if row["role"] == "admin" else DEFAULT_MEMBER_SCOPES
    return principal_from_user_row(
        row,
        scopes=scopes,
        auth_method="session",
        actor=f"session:{row['slug']}",
        session_id=row["session_id"],
    )


async def list_sessions(db: Database, user_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT id, user_id, user_agent, created_at, last_seen_at, expires_at, revoked_at
        FROM sessions
        WHERE user_id = ? AND revoked_at IS NULL
        ORDER BY last_seen_at DESC
        """,
        (user_id,),
    )
    now = datetime.now(timezone.utc)
    return [dict(r) for r in rows if not _is_expired(r.get("expires_at"), now)]


async def revoke_session(db: Database, *, user_id: str, session_id: str) -> bool:
    cursor = await db.execute(
        "UPDATE sessions SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
        (utc_now_iso(), session_id, user_id),
    )
    return (cursor.rowcount or 0) == 1


async def revoke_session_by_token(db: Database, raw_token: str) -> bool:
    if not raw_token:
        return False
    cursor = await db.execute(
        "UPDATE sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
        (utc_now_iso(), hash_token(raw_token.strip())),
    )
    return (cursor.rowcount or 0) == 1


# ---------- Scoped Per-User Personal Access Tokens (PATs, SHA-256 hashed) ----------


def normalize_scopes(scopes: list[str] | frozenset[str] | None, *, role: UserRole) -> frozenset[str]:
    if not scopes:
        return frozenset({"mcp", "mail:read", "chat"})
    cleaned = frozenset(s.strip() for s in scopes if s and s.strip())
    if not cleaned:
        raise ValueError("At least one scope is required.")
    invalid = cleaned - set(VALID_SCOPES)
    if invalid:
        raise ValueError(f"Unsupported scope(s): {', '.join(sorted(invalid))}")
    if role != "admin" and ({"*", "admin"} & cleaned):
        raise AuthForbiddenError("Only admin users may mint tokens with 'admin' or '*' scopes.")
    return cleaned


def _public_token(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out.pop("token_hash", None)
    raw_scopes = out.pop("scopes_json", "[]")
    try:
        out["scopes"] = json.loads(raw_scopes) if raw_scopes else []
    except json.JSONDecodeError:
        out["scopes"] = []
    return out


async def create_user_token(
    db: Database,
    *,
    user_id: str,
    name: str,
    scopes: list[str] | None = None,
    expires_days: int | None = None,
) -> tuple[dict[str, Any], str]:
    user = await db.fetchone("SELECT * FROM users WHERE id = ?", (user_id,))
    if user is None:
        raise ValueError(f"User {user_id!r} not found.")
    role: UserRole = "admin" if user["role"] == "admin" else "member"
    norm_scopes = normalize_scopes(scopes, role=role)
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        raise ValueError("Token name is required.")

    raw_token = generate_opaque_token(prefix="atr_")
    token_hash = hash_token(raw_token)
    token_prefix = f"{raw_token[:10]}…"
    now = datetime.now(timezone.utc)
    expires_at = (
        (now + timedelta(days=expires_days)).isoformat() if expires_days and expires_days > 0 else None
    )
    token_id = new_id()
    await db.execute(
        """
        INSERT INTO user_tokens (
            id, user_id, name, token_prefix, token_hash, scopes_json, expires_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            token_id,
            user_id,
            clean_name,
            token_prefix,
            token_hash,
            json.dumps(sorted(norm_scopes)),
            expires_at,
            now.isoformat(),
        ),
    )
    row = await db.fetchone("SELECT * FROM user_tokens WHERE id = ?", (token_id,))
    assert row is not None
    return _public_token(row), raw_token


async def lookup_user_token(db: Database, raw_token: str) -> AuthPrincipal | None:
    if not raw_token or not raw_token.strip():
        return None
    token_hash = hash_token(raw_token.strip())
    row = await db.fetchone(
        """
        SELECT t.id AS pat_id, t.name AS pat_name, t.scopes_json, t.expires_at, t.revoked_at,
               u.id, u.slug, u.email, u.display_name, u.role, u.active
        FROM user_tokens t
        JOIN users u ON u.id = t.user_id
        WHERE t.token_hash = ?
        """,
        (token_hash,),
    )
    if row is None or row["revoked_at"] or not row["active"] or _is_expired(row["expires_at"]):
        return None

    try:
        scopes_list = json.loads(row["scopes_json"] or "[]")
    except json.JSONDecodeError:
        scopes_list = []
    scopes = frozenset(str(s) for s in scopes_list)
    await db.execute(
        "UPDATE user_tokens SET last_used_at = ? WHERE id = ?",
        (utc_now_iso(), row["pat_id"]),
    )
    return principal_from_user_row(
        row,
        scopes=scopes,
        auth_method="pat",
        actor=f"pat:{row['slug']}:{row['pat_name']}",
    )


async def list_user_tokens(db: Database, user_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        """
        SELECT * FROM user_tokens
        WHERE user_id = ?
        ORDER BY created_at DESC
        """,
        (user_id,),
    )
    return [_public_token(r) for r in rows]


async def revoke_user_token(db: Database, *, user_id: str, token_id: str) -> bool:
    cursor = await db.execute(
        "UPDATE user_tokens SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
        (utc_now_iso(), token_id, user_id),
    )
    return (cursor.rowcount or 0) == 1
