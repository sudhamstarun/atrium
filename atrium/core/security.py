"""Private auth middleware and secret management helpers (1Password + legacy Keychain)."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence

import keyring
from keyring.errors import KeyringError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from atrium.core.secrets import SecretStore, SecretStoreError

logger = logging.getLogger(__name__)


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
    """Resolve the Atrium Bearer token via the configured SecretStore, with env fallback."""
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
    """Persist the Atrium Bearer token in the configured SecretStore and return its op:// ref."""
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
    """Constant-time validation of the request's Bearer token."""
    if not expected_token:
        return False
    provided = extract_bearer_token(request)
    if not provided:
        return False
    return secrets.compare_digest(provided, expected_token)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Protects all configured prefixes (default: `/v1`, `/mcp`) with Bearer token auth.

    Non-protected routes (e.g. minimal `/health`, `/ui`) are passed through; `/health`
    checks `request.state.authenticated` itself before exposing detailed diagnostics.
    """

    def __init__(
        self,
        app,
        protected_prefix: str | None = None,
        protected_prefixes: Sequence[str] | None = None,
    ) -> None:
        super().__init__(app)
        if protected_prefixes is not None:
            prefixes = [p.rstrip("/") for p in protected_prefixes if p]
        elif protected_prefix is not None:
            prefixes = [protected_prefix.rstrip("/")]
        else:
            prefixes = ["/v1", "/mcp"]
        self.protected_prefixes: tuple[str, ...] = tuple(prefixes)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        expected_token: str | None = getattr(request.app.state, "api_token", None)
        path = request.url.path
        is_protected = any(
            path == prefix or path.startswith(f"{prefix}/")
            for prefix in self.protected_prefixes
        )

        authenticated = is_bearer_token_valid(request, expected_token)
        request.state.authenticated = authenticated

        if is_protected:
            if not expected_token:
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": (
                            "Atrium API token is not configured. Run `atrium token` (1Password) "
                            "or set ATRIUM_API_TOKEN with ATRIUM_SECRETS_BACKEND=env for testing."
                        )
                    },
                )
            if not authenticated:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or missing Bearer token."},
                    headers={"WWW-Authenticate": "Bearer"},
                )

        return await call_next(request)
