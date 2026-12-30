"""Health endpoint tests for Ollama up vs. down and auth gating."""

from __future__ import annotations

from tests.conftest import AUTH_HEADERS, make_ollama_transport


async def test_health_when_ollama_up(make_client) -> None:
    client, _ = await make_client(transport=make_ollama_transport(reachable=True))

    # Minimal unauthenticated response
    unauth = await client.get("/health")
    assert unauth.status_code == 200
    body = unauth.json()
    assert body["status"] == "ok"
    assert body["ollama_reachable"] is True
    assert "uptime_seconds" in body
    assert "loaded_models" not in body
    assert "host" not in body

    # Detailed authenticated response
    authed = await client.get("/health", headers=AUTH_HEADERS)
    assert authed.status_code == 200
    detail = authed.json()
    assert detail["status"] == "ok"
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
    assert body["ollama_reachable"] is False
    assert body["loaded_models"] == []
    assert "llm-ctl on" in body["ollama"]["error"]


async def test_root_redirects_to_ui(make_client) -> None:
    client, _ = await make_client()
    resp = await client.get("/", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/ui"
    ui_resp = await client.get("/ui")
    assert ui_resp.status_code == 200
    assert "Atrium" in ui_resp.text
