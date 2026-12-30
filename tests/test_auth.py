"""Authentication, Keychain fallback, and loopback guardrail tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from atrium.cli import main as cli_main
from atrium.core.security import load_secret
from tests.conftest import AUTH_HEADERS, make_settings


async def test_v1_rejects_missing_and_invalid_token(make_client) -> None:
    client, _ = await make_client()

    # Missing token
    for method, path in [
        ("GET", "/v1/tools"),
        ("GET", "/v1/conversations"),
        ("GET", "/v1/approvals"),
        ("POST", "/v1/chat"),
    ]:
        resp = await client.request(method, path)
        assert resp.status_code == 401
        assert resp.headers.get("www-authenticate") == "Bearer"

    # Invalid token
    resp = await client.get("/v1/tools", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401

    # Valid token
    resp = await client.get("/v1/tools", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    tool_names = {t["full_name"] for t in body["tools"]}
    assert {"system.get_server_status", "system.get_current_time"} <= tool_names


async def test_v1_fails_closed_when_token_unconfigured(make_client, tmp_path: Path) -> None:
    settings = make_settings(tmp_path, api_token=None, keyring_enabled=False)
    client, _ = await make_client(settings=settings)
    resp = await client.get("/v1/tools", headers=AUTH_HEADERS)
    assert resp.status_code == 503


def test_load_secret_prefers_keychain_then_falls_back_to_env() -> None:
    with patch("atrium.core.security.keyring.get_password", return_value="keychain_tok"):
        assert load_secret("api_token", env_fallback="env_tok", keyring_enabled=True) == "keychain_tok"

    with patch("atrium.core.security.keyring.get_password", return_value=None):
        assert load_secret("api_token", env_fallback="env_tok", keyring_enabled=True) == "env_tok"

    with patch("atrium.core.security.keyring.get_password", side_effect=RuntimeError("locked")):
        assert load_secret("api_token", env_fallback="env_tok", keyring_enabled=True) == "env_tok"


def test_cli_serve_refuses_non_loopback_bind(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["serve", "--host", "0.0.0.0"])
    assert rc == 2
    assert "Refusing to bind" in capsys.readouterr().err
