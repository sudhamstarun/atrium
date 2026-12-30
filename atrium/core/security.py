"""Authentication middleware (Bearer PATs, HttpOnly sessions + CSRF, legacy bootstrap & Tailscale)."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence

import keyring
from keyring.errors import KeyringError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from atrium.core.auth import (
    ALL_ADMIN_SCOPES,
    DEFAULT_MEMBER_SCOPES,
    AuthPrincipal,
    current_principal,
    get_admin_bootstrap_principal,
    get_user_by_email,
    lookup_session,
    lookup_user_token,
    parse_origins,
    principal_from_user_row,
)
from atrium.core.secrets import SecretStore, SecretStoreError

logger = logging.getLogger(__name__)

_LOOPBACK_CLIENTS = {"127.0.0.1", "::1", "localhost"}
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe Bearer token prefixed with `atr_`."""
    return f"atr_{secrets.token_urlsafe(nbytes)}"


def store_secret(name: str, value: str, *, service: str = "atrium") -> None:
    """Store a secret in the OS Keychain (legacy Phase 1 helper)."""
    keyring.set_password(service, name, value)


def load_secret(
    name: str,
    *,
    service: str = "atrium",
    env_fallback: str | None = None,
    keyring_enabled: bool = True,
) -> str | None:
    """Load a secret from Keychain first, falling back to an explicit env/.env value."""
    if keyring_enabled:
        try:
            secret = keyring.get_password(service, name)
            if secret and secret.strip():
                return secret.strip()
        except (KeyringError, RuntimeError, OSError) as exc:
            logger.warning("Keyring lookup failed for service=%r name=%r: %s", service, name, exc)

    if env_fallback and env_fallback.strip():
        return env_fallback.strip()
    return None


async def load_api_token(secret_store: SecretStore, settings) -> str | None:
    """Resolve the Atrium bootstrap Bearer token via SecretStore, with env fallback."""
    op_ref = getattr(settings, "op_api_token_ref", "op://Atrium/Atrium API/token")
    try:
        token = await secret_store.get(op_ref)
        if token and token.strip():
            return token.strip()
    except SecretStoreError as exc:
        logger.warning("SecretStore lookup failed for %r: %s", op_ref, exc)

    env_fallback = getattr(settings, "api_token", None)
    if env_fallback and env_fallback.strip():
        return env_fallback.strip()
    return None


async def store_api_token(
    secret_store: SecretStore,
    token: str,
    *,
    item_title: str = "Atrium API",
    field: str = "token",
) -> str:
    """Persist the Atrium bootstrap Bearer token in SecretStore and return its op:// ref."""
    return await secret_store.put(item_title, field, token, category="API Credential")


def extract_bearer_token(request: Request) -> str | None:
    """Extract the token from an `Authorization: Bearer <token>` header."""
    auth_header = request.headers.get("authorization")
    if not auth_header:
        return None
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def is_bearer_token_valid(request: Request, expected_token: str | None) -> bool:
    """Constant-time validation of the request's Bearer token against the bootstrap token."""
    if not expected_token:
        return False
    provided = extract_bearer_token(request)
    if not provided:
        return False
    return secrets.compare_digest(provided, expected_token)


def parse_allowed_logins(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    if not raw:
        return ()
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    return tuple(dict.fromkeys(entry.strip().lower() for entry in items if entry and entry.strip()))


def extract_tailscale_login(
    request: Request,
    *,
    enabled: bool,
    allowed_logins: tuple[str, ...],
) -> str | None:
    """Validate `Tailscale-User-Login` injected by local `tailscale serve` over loopback."""
    if not enabled or not allowed_logins:
        return None
    if request.headers.get("authorization"):
        return None
    client_host = request.client.host if request.client else ""
    if client_host not in _LOOPBACK_CLIENTS:
        return None
    raw_login = (request.headers.get("tailscale-user-login") or "").strip().lower()
    if not raw_login:
        return None
    for allowed in allowed_logins:
        if secrets.compare_digest(raw_login, allowed):
            return raw_login
    return None


def _check_csrf(request: Request, allowed_origins: list[str]) -> str | None:
    """Return an error detail string if a mutating cookie request fails CSRF checks."""
    if request.method.upper() not in _MUTATING_METHODS:
        return None
    csrf_hdr = (request.headers.get("x-atrium-csrf") or "").strip()
    if csrf_hdr != "1":
        return "CSRF check failed: missing X-Atrium-CSRF: 1 header."
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin and allowed_origins and origin not in allowed_origins:
        return f"CSRF check failed: disallowed Origin {origin!r}."
    if origin and not allowed_origins:
        return f"CSRF check failed: Origin {origin!r} not in allowlist."
    return None


class AuthMiddleware(BaseHTTPMiddleware):
    """Multi-user auth, CSRF, and ContextVar tenancy middleware.

    Resolution order:
    1. Explicit `Authorization: Bearer <token>`:
       - Hashed `user_tokens` PAT lookup (scoped, expirable, revocable)
       - Legacy 1Password bootstrap `api_token` (`usr_admin`, full scopes)
       Never falls back to cookie or Tailscale auth when an explicit Authorization header is invalid.
    2. `atrium_session` `HttpOnly` cookie (never accepted on `/mcp`):
       - Enforces CSRF guard (`X-Atrium-CSRF: 1` + `Origin` allowlist) on mutating methods.
    3. Optional legacy Tailscale allowlist mapped to matching active `users.email` (never on `/mcp`).
    """

    def __init__(
        self,
        app,
        protected_prefix: str | None = None,
        protected_prefixes: Sequence[str] | None = None,
        tailscale_auth_enabled: bool = False,
        tailscale_allowed_logins: str | Sequence[str] = "",
        cookie_excluded_prefixes: Sequence[str] = ("/mcp",),
        session_cookie_name: str = "atrium_session",
        webauthn_origins: str | Sequence[str] = "",
    ) -> None:
        super().__init__(app)
        if protected_prefixes is not None:
            prefixes = [p.rstrip("/") for p in protected_prefixes if p]
        elif protected_prefix is not None:
            prefixes = [protected_prefix.rstrip("/")]
        else:
            prefixes = ["/v1", "/mcp"]
        self.protected_prefixes: tuple[str, ...] = tuple(prefixes)
        self.tailscale_auth_enabled = bool(tailscale_auth_enabled)
        self.tailscale_allowed_logins = parse_allowed_logins(tailscale_allowed_logins)
        self.cookie_excluded_prefixes: tuple[str, ...] = tuple(
            p.rstrip("/") for p in cookie_excluded_prefixes if p
        )
        self.session_cookie_name = session_cookie_name
        self.allowed_origins = parse_origins(
            list(webauthn_origins) if not isinstance(webauthn_origins, str) else webauthn_origins
        )

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        settings = getattr(request.app.state, "settings", None)
        expected_token: str | None = getattr(request.app.state, "api_token", None)
        db = getattr(request.app.state, "db", None)
        path = request.url.path

        is_protected = any(
            path == prefix or path.startswith(f"{prefix}/")
            for prefix in self.protected_prefixes
        )
        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        is_cookie_excluded = any(
            path == prefix or path.startswith(f"{prefix}/")
            for prefix in self.cookie_excluded_prefixes
        )

        # Read runtime settings if overridden via app.state.settings
        cookie_name = getattr(settings, "session_cookie_name", self.session_cookie_name)
        allowed_origins = (
            parse_origins(getattr(settings, "webauthn_origins", None))
            if settings is not None
            else self.allowed_origins
        )
        ts_enabled = (
            bool(getattr(settings, "tailscale_auth_enabled", False))
            if settings is not None
            else self.tailscale_auth_enabled
        )
        ts_allowed = (
            parse_allowed_logins(getattr(settings, "tailscale_allowed_logins", ""))
            if settings is not None
            else self.tailscale_allowed_logins
        )

        has_auth_header = bool(request.headers.get("authorization"))
        bearer_token = extract_bearer_token(request)
        principal: AuthPrincipal | None = None

        if has_auth_header:
            if bearer_token:
                if db is not None:
                    principal = await lookup_user_token(db, bearer_token)
                if principal is None and expected_token and secrets.compare_digest(bearer_token, expected_token):
                    if db is not None:
                        principal = await get_admin_bootstrap_principal(db)
                    else:
                        principal = AuthPrincipal(
                            user_id="usr_admin",
                            slug="tarun",
                            email="admin@example.com",
                            display_name="Tarun",
                            role="admin",
                            scopes=ALL_ADMIN_SCOPES,
                            auth_method="bootstrap_token",
                            actor="token:bootstrap",
                        )
        elif not is_cookie_excluded:
            raw_cookie = request.cookies.get(cookie_name)
            if raw_cookie and db is not None:
                principal = await lookup_session(db, raw_cookie)
                if principal is not None and (is_protected or path == "/auth/logout"):
                    csrf_err = _check_csrf(request, allowed_origins)
                    if csrf_err is not None:
                        return JSONResponse(status_code=403, content={"detail": csrf_err})

            if principal is None and ts_enabled and db is not None:
                ts_login = extract_tailscale_login(
                    request,
                    enabled=ts_enabled,
                    allowed_logins=ts_allowed,
                )
                if ts_login:
                    user_row = await get_user_by_email(db, ts_login)
                    if user_row is not None and user_row["active"]:
                        scopes = ALL_ADMIN_SCOPES if user_row["role"] == "admin" else DEFAULT_MEMBER_SCOPES
                        principal = principal_from_user_row(
                            user_row,
                            scopes=scopes,
                            auth_method="tailscale",
                            actor=f"tailscale:{user_row['slug']}",
                        )
                    else:
                        # Single-user legacy Tailscale fallback when login is a non-email handle (e.g. @github)
                        # mapped strictly to usr_admin if it is the configured admin allowlist.
                        admin_row = await get_user_by_email(
                            db,
                            getattr(settings, "admin_email", "admin@example.com"),
                        )
                        if admin_row is not None and admin_row["active"] and admin_row["role"] == "admin":
                            principal = principal_from_user_row(
                                admin_row,
                                scopes=ALL_ADMIN_SCOPES,
                                auth_method="tailscale",
                                actor=f"tailscale:{ts_login}",
                            )

        if is_protected and principal is None:
            if not expected_token and not has_auth_header and not request.cookies.get(cookie_name):
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": (
                            "Atrium API token is not configured. Run `atrium token` (1Password) "
                            "or set ATRIUM_API_TOKEN with ATRIUM_SECRETS_BACKEND=env for testing."
                        )
                    },
                )
            if has_auth_header and not expected_token and bearer_token:
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": (
                            "Atrium API token is not configured. Run `atrium token` (1Password) "
                            "or set ATRIUM_API_TOKEN with ATRIUM_SECRETS_BACKEND=env for testing."
                        )
                    },
                )
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication required (Passkey session or valid Bearer token)."},
                headers={"WWW-Authenticate": "Bearer"},
            )

        if is_mcp and principal is not None and not principal.has_scope("mcp"):
            return JSONResponse(
                status_code=403,
                content={"detail": "Token lacks required scope: 'mcp'."},
            )

        request.state.principal = principal
        request.state.authenticated = principal is not None
        request.state.auth_method = principal.auth_method if principal else None
        request.state.auth_user = principal.email if principal else None

        ctx_token = current_principal.set(principal)
        try:
            return await call_next(request)
        finally:
            current_principal.reset(ctx_token)


# Backwards-compatible alias for existing imports/tests.
BearerAuthMiddleware = AuthMiddleware
