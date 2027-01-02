"""Tests for optional dedicated fast-LLM endpoint routing."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from atrium.config import Settings
from atrium.core.llm import StreamResult
from atrium.core.scheduler import JobContext
from atrium.core.secrets import EnvSecretStore
from atrium.main import create_app


def test_settings_separate_fast_llm_resolution() -> None:
    same = Settings(
        _env_file=None,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
    )
    assert same.has_separate_fast_llm is False
    assert same.effective_fast_llm_base_url == "http://127.0.0.1:8080"
    assert same.effective_fast_llm_provider == "openai"

    split_ollama = Settings(
        _env_file=None,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        fast_llm_base_url="http://127.0.0.1:11434/",
        fast_model="qwen3.5:4b",
    )
    assert split_ollama.has_separate_fast_llm is True
    assert split_ollama.effective_fast_llm_base_url == "http://127.0.0.1:11434"
    assert split_ollama.effective_fast_llm_provider == "ollama"

    split_openai = Settings(
        _env_file=None,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        fast_llm_base_url="http://127.0.0.1:8081",
    )
    assert split_openai.has_separate_fast_llm is True
    assert split_openai.effective_fast_llm_provider == "openai"


async def test_job_context_routes_fast_and_escalation_models() -> None:
    primary = MagicMock()
    primary.complete_json = AsyncMock(return_value=StreamResult(content='{"tier": 2}'))
    fast = MagicMock()
    fast.complete_json = AsyncMock(return_value=StreamResult(content='{"tier": 1}'))
    settings = Settings(_env_file=None, model="local", fast_model="qwen3.5:4b")
    ctx = JobContext(
        job_id="job-1",
        db=MagicMock(),
        llm=primary,
        fast_llm=fast,
        registry=MagicMock(),
        settings=settings,
        payload={},
    )

    res_default = await ctx.complete_json([{"role": "user", "content": "hi"}])
    assert res_default.content == '{"tier": 1}'
    assert fast.complete_json.await_count == 1
    assert primary.complete_json.await_count == 0

    res_fast_explicit = await ctx.complete_json(
        [{"role": "user", "content": "hi"}],
        model="qwen3.5:4b",
    )
    assert res_fast_explicit.content == '{"tier": 1}'
    assert fast.complete_json.await_count == 2
    assert primary.complete_json.await_count == 0

    res_escalate = await ctx.complete_json(
        [{"role": "user", "content": "hi"}],
        model="local",
    )
    assert res_escalate.content == '{"tier": 2}'
    assert primary.complete_json.await_count == 1


def test_create_app_wires_separate_fast_llm(tmp_path: Path) -> None:
    secrets = EnvSecretStore(initial={"op://Atrium/Atrium API/token": "test-token"})
    cfg = Settings(
        _env_file=None,
        db_path=tmp_path / "atrium.db",
        secrets_backend="env",
        scheduler_enabled=False,
        mcp_enabled=False,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        fast_llm_base_url="http://127.0.0.1:11434",
        fast_model="qwen3.5:4b",
    )
    app = create_app(cfg, secret_store=secrets)
    with TestClient(app):
        assert app.state.fast_llm is not app.state.llm
        assert app.state.llm.base_url == "http://127.0.0.1:8080"
        assert app.state.fast_llm.base_url == "http://127.0.0.1:11434"
        assert app.state.fast_llm.provider == "ollama"
        assert app.state.scheduler.fast_llm is app.state.fast_llm
