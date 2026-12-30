"""Hermetic tests for 1Password (`op` CLI) and Env secret stores."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from atrium.core.secrets import (
    EnvSecretStore,
    OnePasswordSecretStore,
    SecretStoreError,
    op_ref_to_env_key,
    parse_op_ref,
)


class _FakeProc:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.received_stdin: bytes | None = None

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        self.received_stdin = input
        return self._stdout, self._stderr


async def test_op_read_and_ttl_cache() -> None:
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **_kwargs):
        calls.append(args)
        return _FakeProc(0, stdout="super-secret-value\n")

    store = OnePasswordSecretStore(vault="Atrium", cache_ttl_seconds=60.0, service_account_token_file=None)
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        val1 = await store.get("op://Atrium/Atrium API/token")
        val2 = await store.get("op://Atrium/Atrium API/token")

    assert val1 == "super-secret-value"
    assert val2 == "super-secret-value"
    # Second call served from TTL cache.
    assert len(calls) == 1
    assert calls[0] == ("op", "read", "op://Atrium/Atrium API/token")

    store.invalidate("op://Atrium/Atrium API/token")
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        val3 = await store.get("op://Atrium/Atrium API/token")
    assert val3 == "super-secret-value"
    assert len(calls) == 2


async def test_op_read_not_found_returns_none_and_other_errors_raise() -> None:
    store = OnePasswordSecretStore(vault="Atrium", service_account_token_file=None)

    async def fake_not_found(*_args: str, **_kwargs):
        return _FakeProc(1, stderr='[ERROR] "Missing" isn\'t an item in the "Atrium" vault.')

    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_not_found):
        assert await store.get("op://Atrium/Missing/token") is None

    async def fake_locked(*_args: str, **_kwargs):
        return _FakeProc(1, stderr="[ERROR] You are not currently signed in.")

    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_locked):
        with pytest.raises(SecretStoreError, match="not currently signed in"):
            await store.get("op://Atrium/Atrium API/token")

    with patch.object(asyncio, "create_subprocess_exec", side_effect=FileNotFoundError("op")):
        with pytest.raises(SecretStoreError, match="not found"):
            await store.get("op://Atrium/Atrium API/token")


async def test_op_put_creates_via_stdin_when_missing() -> None:
    calls: list[tuple[tuple[str, ...], bytes | None]] = []

    async def fake_exec(*args: str, **_kwargs):
        if args[1:3] == ("item", "get"):
            proc = _FakeProc(1, stderr='[ERROR] "Mail - gmail" isn\'t an item')
            calls.append((args, None))
            return proc
        proc = _FakeProc(0, stdout="{}")

        orig_communicate = proc.communicate

        async def wrapped(input: bytes | None = None):  # noqa: A002
            calls.append((args, input))
            return await orig_communicate(input=input)

        proc.communicate = wrapped  # type: ignore[method-assign]
        return proc

    store = OnePasswordSecretStore(vault="Atrium", service_account_token_file=None)
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        ref = await store.put("Mail - gmail", "password", "abcd-efgh-ijkl", category="Password")

    assert ref == "op://Atrium/Mail - gmail/password"
    assert calls[0][0] == ("op", "item", "get", "Mail - gmail", "--vault", "Atrium", "--format", "json")
    create_args, create_stdin = calls[1]
    assert create_args == ("op", "item", "create", "-", "--vault", "Atrium")
    # Secret must travel over stdin JSON, never on CLI argv.
    assert "abcd-efgh-ijkl" not in " ".join(create_args)
    assert create_stdin is not None
    template = json.loads(create_stdin.decode("utf-8"))
    assert template["title"] == "Mail - gmail"
    assert template["category"] == "PASSWORD"
    assert template["fields"][0]["purpose"] == "PASSWORD"
    assert template["fields"][0]["value"] == "abcd-efgh-ijkl"


async def test_op_put_edits_existing_item_and_updates_cache() -> None:
    calls: list[tuple[tuple[str, ...], bytes | None]] = []
    existing_item = {
        "id": "item-1",
        "title": "Atrium API",
        "fields": [{"id": "token", "label": "token", "type": "CONCEALED", "value": "old_tok"}],
    }

    async def fake_exec(*args: str, **_kwargs):
        if args[1:3] == ("item", "get"):
            proc = _FakeProc(0, stdout=json.dumps(existing_item))
            calls.append((args, None))
            return proc
        proc = _FakeProc(0, stdout="{}")
        orig_communicate = proc.communicate

        async def wrapped(input: bytes | None = None):  # noqa: A002
            calls.append((args, input))
            return await orig_communicate(input=input)

        proc.communicate = wrapped  # type: ignore[method-assign]
        return proc

    store = OnePasswordSecretStore(vault="Atrium", cache_ttl_seconds=60.0, service_account_token_file=None)
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        ref = await store.put("Atrium API", "token", "new_tok_123")
        cached = await store.get(ref)

    assert ref == "op://Atrium/Atrium API/token"
    assert cached == "new_tok_123"
    assert calls[0][0] == ("op", "item", "get", "Atrium API", "--vault", "Atrium", "--format", "json")
    edit_args, edit_stdin = calls[1]
    assert edit_args == ("op", "item", "edit", "Atrium API", "--vault", "Atrium")
    assert "new_tok_123" not in " ".join(edit_args)
    assert edit_stdin is not None
    updated_doc = json.loads(edit_stdin.decode("utf-8"))
    assert updated_doc["fields"][0]["value"] == "new_tok_123"


async def test_env_secret_store_and_ref_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_op_ref("op://Atrium/Mail - work/msal_cache") == ("Atrium", "Mail - work", "msal_cache")
    assert op_ref_to_env_key("op://Atrium/Atrium API/token") == "ATRIUM_SECRET_ATRIUM_API_TOKEN"

    monkeypatch.setenv("ATRIUM_SECRET_MAIL_GMAIL_PASSWORD", "env-app-pw")
    store = EnvSecretStore(vault="Atrium")
    assert await store.get("op://Atrium/Mail - gmail/password") == "env-app-pw"
    ref = await store.put("Mail - outlook", "msal_cache", '{"token": 1}')
    assert ref == "op://Atrium/Mail - outlook/msal_cache"
    assert await store.get(ref) == '{"token": 1}'


async def test_op_reads_service_account_token_file_when_env_unset(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_file = tmp_path / "op-sa-token"
    token_file.write_text("ops_from_file_123\n", encoding="utf-8")
    token_file.chmod(0o600)

    seen_envs: list[dict[str, str] | None] = []

    async def fake_exec(*_args: str, **kwargs):
        seen_envs.append(kwargs.get("env"))
        return _FakeProc(0, stdout="secret-val\n")

    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)
    store = OnePasswordSecretStore(vault="Atrium", service_account_token_file=token_file)
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        assert await store.get("op://Atrium/Atrium API/token") == "secret-val"
    assert seen_envs[0] is not None
    assert seen_envs[0]["OP_SERVICE_ACCOUNT_TOKEN"] == "ops_from_file_123"

    # Existing env var takes precedence over token file.
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "ops_from_env_999")
    store.invalidate()
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        assert await store.get("op://Atrium/Atrium API/token") == "secret-val"
    assert seen_envs[1] is None

    # Missing token file gracefully passes env=None (desktop biometric fallback).
    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)
    store_missing = OnePasswordSecretStore(vault="Atrium", service_account_token_file=tmp_path / "nope")
    with patch.object(asyncio, "create_subprocess_exec", side_effect=fake_exec):
        assert await store_missing.get("op://Atrium/Atrium API/token") == "secret-val"
    assert seen_envs[2] is None
