"""Secret storage backends: 1Password (`op` CLI) and hermetic env/memory store."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import time
import weakref
from pathlib import Path
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)

_OP_REF_RE = re.compile(r"^op://([^/]+)/([^/]+)/(.+)$")
DEFAULT_SA_TOKEN_FILE = Path.home() / ".config" / "atrium" / "op-sa-token"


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


_OP_PUT_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _get_op_put_lock(vault: str, item_title: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    bucket = _OP_PUT_LOCKS.get(loop)
    if bucket is None:
        bucket = {}
        _OP_PUT_LOCKS[loop] = bucket
    key = (vault, item_title)
    lock = bucket.get(key)
    if lock is None:
        lock = asyncio.Lock()
        bucket[key] = lock
    return lock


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
        # Cache secrets for 24h so periodic jobs barely touch 1Password rate limits.
        cache_ttl_seconds: float = 86400.0,
        service_account_token_file: Path | None = DEFAULT_SA_TOKEN_FILE,
    ) -> None:
        self.vault = vault
        self.op_binary = op_binary
        self.cache_ttl_seconds = cache_ttl_seconds
        self.service_account_token_file = service_account_token_file
        self._warned_token_file_perms = False
        self._cache: dict[str, tuple[float, str]] = {}

    def _build_op_env(self) -> dict[str, str] | None:
        if os.environ.get("OP_SERVICE_ACCOUNT_TOKEN"):
            return None
        token_file = self.service_account_token_file
        if token_file is None:
            return None
        try:
            if not token_file.is_file():
                return None
            mode = stat.S_IMODE(token_file.stat().st_mode)
            if (mode & 0o077) != 0 and not self._warned_token_file_perms:
                logger.warning(
                    "1Password Service Account token file %s has permissive mode %o; run `chmod 600 %s`.",
                    token_file,
                    mode,
                    token_file,
                )
                self._warned_token_file_perms = True
            token = token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("Failed to read 1Password Service Account token file %s: %s", token_file, exc)
            return None
        if not token:
            return None
        return {**os.environ, "OP_SERVICE_ACCOUNT_TOKEN": token}

    def invalidate(self, ref: str | None = None) -> None:
        """Invalidate one cached reference or the entire cache."""
        if ref is None:
            self._cache.clear()
        else:
            self._cache.pop(ref, None)

    async def _run_op(self, args: list[str], *, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
        op_env = self._build_op_env()
        try:
            proc = await asyncio.create_subprocess_exec(
                self.op_binary,
                *args,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=op_env,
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
        async with _get_op_put_lock(self.vault, item_title):
            last_err = ""
            for attempt in range(2):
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
                    if rc == 0:
                        break
                    last_err = f"op item edit failed for {item_title!r}.{field}: {stderr or f'exit {rc}'}"
                    if attempt == 0 and "(409)" in (stderr or ""):
                        await asyncio.sleep(0.5)
                        continue
                    raise SecretStoreError(last_err)
                elif self._is_not_found_error(err_get):
                    # Pipe item JSON template via stdin (`-` required by op CLI v2) so secrets
                    # are never passed on CLI argv.
                    category_key = category.upper().replace(" ", "_")
                    field_doc: dict[str, str] = {
                        "id": field,
                        "label": field,
                        "type": "CONCEALED",
                        "value": value,
                    }
                    if category_key == "PASSWORD" and field == "password":
                        field_doc["purpose"] = "PASSWORD"
                    template = {
                        "title": item_title,
                        "category": category_key,
                        "fields": [field_doc],
                    }
                    rc, _, stderr = await self._run_op(
                        ["item", "create", "-", "--vault", self.vault],
                        stdin_bytes=json.dumps(template).encode("utf-8"),
                    )
                    if rc == 0:
                        break
                    last_err = f"op item create failed for {item_title!r}: {stderr or f'exit {rc}'}"
                    if attempt == 0 and "(409)" in (stderr or ""):
                        await asyncio.sleep(0.5)
                        continue
                    raise SecretStoreError(last_err)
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


def build_secret_store(
    settings,
    *,
    initial_env_secrets: dict[str, str] | None = None,
) -> SecretStore:
    """Construct the configured SecretStore (`op` or `env`)."""
    backend = (getattr(settings, "secrets_backend", "op") or "op").lower()
    vault = getattr(settings, "op_vault", "Atrium")
    if backend == "env":
        initial = dict(initial_env_secrets or {})
        api_token = getattr(settings, "api_token", None)
        api_token_ref = getattr(settings, "op_api_token_ref", f"op://{vault}/Atrium API/token")
        if api_token and api_token_ref not in initial:
            initial[api_token_ref] = api_token
        return EnvSecretStore(vault=vault, initial=initial)
    if backend == "op":
        return OnePasswordSecretStore(vault=vault)
    raise ValueError(f"Unsupported ATRIUM_SECRETS_BACKEND: {backend!r} (expected 'op' or 'env').")
