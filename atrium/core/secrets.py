"""Secret storage backends: 1Password (`op` CLI) and hermetic env/memory store."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Protocol, runtime_checkable

import keyring
from keyring.errors import KeyringError

logger = logging.getLogger(__name__)

_OP_REF_RE = re.compile(r"^op://([^/]+)/([^/]+)/(.+)$")
_KEYCHAIN_REF_RE = re.compile(r"^keychain://([^/]+)/(.+)$")


class SecretStoreError(RuntimeError):
    """Raised when a secret store operation fails (missing/locked `op`, permission error, etc.)."""


def parse_op_ref(ref: str) -> tuple[str, str, str]:
    """Parse `op://<vault>/<item>/<field>` into `(vault, item, field)`."""
    match = _OP_REF_RE.match(ref.strip())
    if not match:
        raise ValueError(f"Invalid 1Password reference: {ref!r}")
    return match.group(1), match.group(2), match.group(3)


def format_op_ref(vault: str, item_title: str, field: str) -> str:
    """Build a canonical `op://<vault>/<item>/<field>` reference."""
    return f"op://{vault}/{item_title}/{field}"


def op_ref_to_env_key(ref: str) -> str:
    """Convert an `op://` reference to a deterministic environment variable name.

    Example: `op://Atrium/Atrium API/token` -> `ATRIUM_SECRET_ATRIUM_API_TOKEN`.
    """
    _, item, field = parse_op_ref(ref)
    raw = f"{item}_{field}".upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", raw).strip("_")
    return f"ATRIUM_SECRET_{slug}"


def format_secret_ref(backend: str, vault: str, item_title: str, field: str) -> str:
    """Build a canonical reference string for the active secret backend."""
    if backend == "keyring":
        return f"keychain://{vault}/{_keyring_account_name(item_title, field)}"
    return format_op_ref(vault, item_title, field)


def _keyring_account_name(item_title: str, field: str) -> str:
    """Map `(item_title, field)` to a stable macOS Keychain account name.

    Preserves Phase 1 compatibility for `("Atrium API", "token")` -> `"api_token"`.
    """
    if item_title == "Atrium API" and field == "token":
        return "api_token"
    raw = f"{item_title}:{field}".lower()
    return re.sub(r"[^a-z0-9:._-]+", "_", raw).strip("_")


def ref_to_keyring_account(ref: str) -> str:
    """Resolve `keychain://...` or `op://...` into a macOS Keychain account name."""
    kc_match = _KEYCHAIN_REF_RE.match(ref.strip())
    if kc_match:
        return kc_match.group(2)
    _, item, field = parse_op_ref(ref)
    return _keyring_account_name(item, field)


@runtime_checkable
class SecretStore(Protocol):
    """Async secret storage protocol backed by 1Password or env/memory in tests."""

    async def get(self, ref: str) -> str | None:
        """Read a secret value by `op://` reference. Returns None if not found."""
        ...

    async def put(
        self,
        item_title: str,
        field: str,
        value: str,
        *,
        category: str = "API Credential",
    ) -> str:
        """Create or update a secret field and return its canonical `op://` reference."""
        ...


class OnePasswordSecretStore:
    """SecretStore wrapping the 1Password CLI (`op`) via `asyncio.create_subprocess_exec`.

    Never uses shell interpolation. Supports unattended operation via
    `OP_SERVICE_ACCOUNT_TOKEN` (scoped to the dedicated Atrium vault) or
    local 1Password desktop biometric unlock.
    """

    def __init__(
        self,
        vault: str = "Atrium",
        *,
        op_binary: str = "op",
        cache_ttl_seconds: float = 60.0,
    ) -> None:
        self.vault = vault
        self.op_binary = op_binary
        self.cache_ttl_seconds = cache_ttl_seconds
        self._cache: dict[str, tuple[float, str]] = {}

    def invalidate(self, ref: str | None = None) -> None:
        """Invalidate one cached reference or the entire cache."""
        if ref is None:
            self._cache.clear()
        else:
            self._cache.pop(ref, None)

    async def _run_op(self, args: list[str], *, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.op_binary,
                *args,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise SecretStoreError(
                f"1Password CLI ({self.op_binary!r}) not found. Install it with "
                "`brew install --cask 1password-cli`."
            ) from exc
        except OSError as exc:
            raise SecretStoreError(f"Failed to execute 1Password CLI: {exc}") from exc

        stdout, stderr = await proc.communicate(input=stdin_bytes)
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace").strip(),
            stderr.decode("utf-8", errors="replace").strip(),
        )

    @staticmethod
    def _is_not_found_error(stderr: str) -> bool:
        low = stderr.lower()
        return (
            "isn't an item" in low
            or "item not found" in low
            or "not found" in low
            or "could not find" in low
            or "does not have a field" in low
        )

    async def get(self, ref: str) -> str | None:
        if self.cache_ttl_seconds > 0:
            cached = self._cache.get(ref)
            if cached is not None:
                expires_at, value = cached
                if time.monotonic() < expires_at:
                    return value
                self._cache.pop(ref, None)

        rc, stdout, stderr = await self._run_op(["read", ref])
        if rc != 0:
            if self._is_not_found_error(stderr):
                return None
            raise SecretStoreError(f"op read failed for {ref!r}: {stderr or f'exit {rc}'}")

        if not stdout:
            return None
        if self.cache_ttl_seconds > 0:
            self._cache[ref] = (time.monotonic() + self.cache_ttl_seconds, stdout)
        return stdout

    async def put(
        self,
        item_title: str,
        field: str,
        value: str,
        *,
        category: str = "API Credential",
    ) -> str:
        ref = format_op_ref(self.vault, item_title, field)
        # Check if item already exists so we edit in place rather than creating duplicates.
        rc_get, out_get, err_get = await self._run_op(
            ["item", "get", item_title, "--vault", self.vault, "--format", "json"]
        )
        if rc_get == 0:
            try:
                item_doc = json.loads(out_get)
            except json.JSONDecodeError as exc:
                raise SecretStoreError(
                    f"op item get returned invalid JSON for {item_title!r}: {exc}"
                ) from exc

            fields = item_doc.setdefault("fields", [])
            updated = False
            for entry in fields:
                if entry.get("label") == field or entry.get("id") == field:
                    entry["value"] = value
                    updated = True
                    break
            if not updated:
                fields.append(
                    {
                        "id": field,
                        "label": field,
                        "type": "CONCEALED",
                        "value": value,
                    }
                )

            # Pipe updated item JSON over stdin so secrets never appear on CLI argv.
            rc, _, stderr = await self._run_op(
                ["item", "edit", item_title, "--vault", self.vault],
                stdin_bytes=json.dumps(item_doc).encode("utf-8"),
            )
            if rc != 0:
                raise SecretStoreError(
                    f"op item edit failed for {item_title!r}.{field}: {stderr or f'exit {rc}'}"
                )
        elif self._is_not_found_error(err_get):
            # Pipe item JSON template via stdin (`-` required by op CLI v2) so secrets
            # are never passed on CLI argv.
            template = {
                "title": item_title,
                "category": category.upper().replace(" ", "_"),
                "fields": [
                    {
                        "id": field,
                        "label": field,
                        "type": "CONCEALED",
                        "value": value,
                    }
                ],
            }
            rc, _, stderr = await self._run_op(
                ["item", "create", "-", "--vault", self.vault],
                stdin_bytes=json.dumps(template).encode("utf-8"),
            )
            if rc != 0:
                raise SecretStoreError(
                    f"op item create failed for {item_title!r}: {stderr or f'exit {rc}'}"
                )
        else:
            raise SecretStoreError(
                f"op item get failed for {item_title!r}: {err_get or f'exit {rc_get}'}"
            )

        if self.cache_ttl_seconds > 0:
            self._cache[ref] = (time.monotonic() + self.cache_ttl_seconds, value)
        return ref


class EnvSecretStore:
    """Hermetic in-memory + env-var secret store for pytest and offline local dev."""

    def __init__(
        self,
        vault: str = "Atrium",
        *,
        initial: dict[str, str] | None = None,
    ) -> None:
        self.vault = vault
        self._store: dict[str, str] = dict(initial or {})

    async def get(self, ref: str) -> str | None:
        if ref in self._store:
            val = self._store[ref]
            return val if val else None

        try:
            env_key = op_ref_to_env_key(ref)
        except ValueError:
            env_key = None

        if env_key:
            env_val = os.environ.get(env_key)
            if env_val and env_val.strip():
                return env_val.strip()

        # Convenience mapping for the canonical API token & Entra client ID refs.
        if ref.endswith("/Atrium API/token"):
            tok = os.environ.get("ATRIUM_API_TOKEN")
            if tok and tok.strip():
                return tok.strip()
        if ref.endswith("/Microsoft Entra/client_id"):
            cid = os.environ.get("ATRIUM_MS_CLIENT_ID")
            if cid and cid.strip():
                return cid.strip()

        return None

    async def put(
        self,
        item_title: str,
        field: str,
        value: str,
        *,
        category: str = "API Credential",  # noqa: ARG002
    ) -> str:
        ref = format_op_ref(self.vault, item_title, field)
        self._store[ref] = value
        return ref


class KeyringSecretStore:
    """SecretStore backed directly by macOS Keychain via `keyring`.

    Zero bootstrap tokens, zero subprocess overhead, zero plaintext on disk,
    and works unattended whenever the user session's login Keychain is unlocked.
    """

    def __init__(self, service: str = "atrium") -> None:
        self.service = service

    async def get(self, ref: str) -> str | None:
        try:
            account = ref_to_keyring_account(ref)
        except ValueError as exc:
            raise SecretStoreError(str(exc)) from exc
        try:
            val = await asyncio.to_thread(keyring.get_password, self.service, account)
        except (KeyringError, RuntimeError, OSError) as exc:
            raise SecretStoreError(
                f"Keychain lookup failed for service={self.service!r} account={account!r}: {exc}"
            ) from exc
        if val and val.strip():
            return val.strip()
        return None

    async def put(
        self,
        item_title: str,
        field: str,
        value: str,
        *,
        category: str = "API Credential",  # noqa: ARG002
    ) -> str:
        account = _keyring_account_name(item_title, field)
        try:
            await asyncio.to_thread(keyring.set_password, self.service, account, value)
        except (KeyringError, RuntimeError, OSError) as exc:
            raise SecretStoreError(
                f"Keychain write failed for service={self.service!r} account={account!r}: {exc}"
            ) from exc
        return f"keychain://{self.service}/{account}"


def build_secret_store(
    settings,
    *,
    initial_env_secrets: dict[str, str] | None = None,
) -> SecretStore:
    """Construct the configured SecretStore (`keyring`, `op`, or `env`)."""
    backend = (getattr(settings, "secrets_backend", "keyring") or "keyring").lower()
    vault = getattr(settings, "op_vault", "Atrium")
    if backend == "keyring":
        service = getattr(settings, "keyring_service", "atrium")
        return KeyringSecretStore(service=service)
    if backend == "env":
        initial = dict(initial_env_secrets or {})
        api_token = getattr(settings, "api_token", None)
        api_token_ref = getattr(settings, "op_api_token_ref", f"op://{vault}/Atrium API/token")
        if api_token and api_token_ref not in initial:
            initial[api_token_ref] = api_token
        return EnvSecretStore(vault=vault, initial=initial)
    if backend == "op":
        return OnePasswordSecretStore(vault=vault)
    raise ValueError(
        f"Unsupported ATRIUM_SECRETS_BACKEND: {backend!r} (expected 'keyring', 'op', or 'env')."
    )
