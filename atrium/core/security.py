"""Private auth middleware and macOS Keychain (keyring) secret management."""

from __future__ import annotations

import logging
import secrets

import keyring
from keyring.errors import KeyringError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe Bearer token prefixed with `atr_`."""
    return f"atr_{secrets.token_urlsafe(nbytes)}"


def store_secret(name: str, value: str, *, service: str = "atrium") -> None:
    """Store a secret in the OS Keychain (macOS Keychain via keyring)."""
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
    """Protects all `/v1/*` routes with Bearer token authentication.

    Non-`/v1/` routes (e.g. minimal `/health`, `/ui`) are passed through; `/health`
    checks `request.state.authenticated` (or `is_bearer_token_valid`) itself before
    exposing detailed diagnostics.
    """

    def __init__(self, app, protected_prefix: str = "/v1") -> None:
        super().__init__(app)
        self.protected_prefix = protected_prefix.rstrip("/")

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        expected_token: str | None = getattr(request.app.state, "api_token", None)
        path = request.url.path
        is_protected = path == self.protected_prefix or path.startswith(f"{self.protected_prefix}/")

        authenticated = is_bearer_token_valid(request, expected_token)
        request.state.authenticated = authenticated

        if is_protected:
            if not expected_token:
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": (
                            "Atrium API token is not configured. Run `make token` (macOS Keychain) "
                            "or set ATRIUM_API_TOKEN for local dev/testing."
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
