"""Health endpoint tests for Ollama and OpenAI-compatible (Splash) backends."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import AUTH_HEADERS, make_ollama_transport, make_openai_transport, make_settings


async def test_health_when_ollama_up(make_client) -> None:
    client, _ = await make_client(transport=make_ollama_transport(reachable=True))

    # Minimal unauthenticated response
    unauth = await client.get("/health")
    assert unauth.status_code == 200
    body = unauth.json()
    assert body["status"] == "ok"
    assert body["llm_reachable"] is True
    assert body["ollama_reachable"] is True
    assert "uptime_seconds" in body
    assert "loaded_models" not in body
    assert "host" not in body

    # Detailed authenticated response
    authed = await client.get("/health", headers=AUTH_HEADERS)
    assert authed.status_code == 200
    detail = authed.json()
    assert detail["status"] == "ok"
    assert detail["llm"]["reachable"] is True
    assert detail["loaded_models"][0]["name"] == "qwen4:latest"
    assert detail["queue_depth"] == {"high": 0, "low": 0, "in_flight": 0, "total": 0}
    assert "disk" in detail["host"]
    assert "system" in detail["modules"]


async def test_health_when_ollama_down(make_client) -> None:
    client, _ = await make_client(transport=make_ollama_transport(reachable=False))

    resp = await client.get("/health", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["llm_reachable"] is False
    assert body["ollama_reachable"] is False
    assert body["loaded_models"] == []
    assert "llm-ctl on" in body["llm"]["error"]


async def test_health_when_splash_openai_up(make_client, tmp_path: Path) -> None:
    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        model="Qwen4-35B-A3B",
        fast_model="Qwen4-35B-A3B",
    )
    client, _ = await make_client(settings=cfg, transport=make_openai_transport(reachable=True))

    resp = await client.get("/health", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["llm_reachable"] is True
    assert body["llm"]["provider"] == "openai"
    assert body["loaded_models"][0]["name"] == "Qwen4-35B-A3B"
    assert body["llm"]["available_models_count"] == 1


async def test_health_when_splash_openai_down(make_client, tmp_path: Path) -> None:
    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
    )
    client, _ = await make_client(settings=cfg, transport=make_openai_transport(reachable=False))

    resp = await client.get("/health", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["llm_reachable"] is False
    assert "llm-ctl on" not in body["llm"]["error"]


async def test_root_redirects_to_ui(make_client) -> None:
    client, _ = await make_client()
    resp = await client.get("/", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/ui"
    ui_resp = await client.get("/ui")
    assert ui_resp.status_code == 200
    assert "Atrium" in ui_resp.text
