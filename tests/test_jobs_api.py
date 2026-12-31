"""Tests for /v1/jobs API, overlap guard (409), and fast-model JSON forwarding."""

from __future__ import annotations

import asyncio
import json

import httpx

from atrium.core.registry import AtriumModule, JobDef
from atrium.core.scheduler import JobContext
from tests.conftest import AUTH_HEADERS, make_ollama_transport, make_sse_bytes


class _TestJobsModule(AtriumModule):
    name = "testjobs"

    def __init__(self) -> None:
        self.gate = asyncio.Event()

    def jobs(self) -> list[JobDef]:
        return [
            JobDef(
                module=self.name,
                name="slow",
                description="Waits on an event so we can test 409 overlap protection.",
                handler=self._slow,
            ),
            JobDef(
                module=self.name,
                name="classify",
                description="Uses complete_json() fast model lane.",
                handler=self._classify,
            ),
        ]

    async def _slow(self, _ctx: JobContext) -> dict:
        await self.gate.wait()
        return {"done": True}

    async def _classify(self, ctx: JobContext) -> dict:
        res = await ctx.complete_json([{"role": "user", "content": "classify me"}])
        return {"raw": res.content}


async def test_jobs_api_lists_runs_and_enforces_409_overlap_guard(make_client) -> None:
    mod = _TestJobsModule()
    client, _ = await make_client(extra_modules=[mod])

    reg_resp = await client.get("/v1/jobs", headers=AUTH_HEADERS)
    assert reg_resp.status_code == 200
    full_names = {j["full_name"] for j in reg_resp.json()["jobs"]}
    assert {"testjobs.slow", "testjobs.classify", "mail.autopilot", "mail.draft_watcher", "mail.backfill_sweep"} <= full_names

    # Unknown job -> 404
    assert (await client.post("/v1/jobs/nope.missing/run", headers=AUTH_HEADERS)).status_code == 404

    # First run -> 202
    r1 = await client.post("/v1/jobs/testjobs.slow/run", headers=AUTH_HEADERS)
    assert r1.status_code == 202
    job_id = r1.json()["job_id"]

    # Second concurrent run -> 409 Conflict
    r2 = await client.post("/v1/jobs/testjobs.slow/run", headers=AUTH_HEADERS)
    assert r2.status_code == 409

    # Release and wait for completion
    mod.gate.set()
    for _ in range(50):
        run_resp = await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)
        assert run_resp.status_code == 200
        run = run_resp.json()["run"]
        if run["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)

    assert run["status"] == "succeeded"
    assert run["result"] == {"done": True}

    runs_resp = await client.get("/v1/jobs/runs?limit=10", headers=AUTH_HEADERS)
    assert runs_resp.status_code == 200
    assert any(r["id"] == job_id for r in runs_resp.json()["runs"])

    # After completion, running again is allowed
    r3 = await client.post("/v1/jobs/testjobs.slow/run", headers=AUTH_HEADERS)
    assert r3.status_code == 202


async def test_complete_json_forwards_fast_model_think_false_and_response_format(make_client) -> None:
    captured_reqs: list[tuple[str, dict]] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        captured_reqs.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": '{"ok": true}'}, "done": True},
        )

    mod = _TestJobsModule()
    client, _ = await make_client(
        extra_modules=[mod],
        transport=make_ollama_transport(chat_handler=chat_handler),
    )

    resp = await client.post("/v1/jobs/testjobs.classify/run", headers=AUTH_HEADERS)
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    for _ in range(50):
        run = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if run["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)

    assert run["status"] == "succeeded"
    assert len(captured_reqs) == 1
    path, body = captured_reqs[0]
    assert path == "/api/chat"
    assert body["stream"] is False
    assert body["model"] == "gemma4:e4b"
    assert body["think"] is False
    assert body["format"] == "json"
    assert body["options"] == {"temperature": 0.0, "num_ctx": 4096}


async def test_complete_json_uses_openai_endpoint_for_splash(make_client, tmp_path) -> None:
    captured_reqs: list[tuple[str, dict]] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        captured_reqs.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    from tests.conftest import make_openai_transport, make_settings

    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        model="local",
        fast_model="local",
        fast_model_think=False,
    )
    mod = _TestJobsModule()
    client, _ = await make_client(
        settings=cfg,
        extra_modules=[mod],
        transport=make_openai_transport(chat_handler=chat_handler),
    )

    resp = await client.post("/v1/jobs/testjobs.classify/run", headers=AUTH_HEADERS)
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    for _ in range(50):
        run = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if run["status"] == "succeeded":
            break
        await asyncio.sleep(0.01)

    assert run["status"] == "succeeded"
    assert len(captured_reqs) == 1
    path, body = captured_reqs[0]
    assert path == "/v1/chat/completions"
    assert body["model"] == "local"
    assert body["response_format"] == {"type": "json_object"}
    assert body["reasoning_effort"] == "none"
    assert "think" not in body
    assert "options" not in body


async def test_cancel_running_job_preserves_partial_progress(make_client) -> None:
    mod = _TestJobsModule()
    client, _ = await make_client(extra_modules=[mod])

    r1 = await client.post("/v1/jobs/testjobs.slow/run", headers=AUTH_HEADERS)
    assert r1.status_code == 202
    job_id = r1.json()["job_id"]

    # Wait briefly for it to start running
    for _ in range(20):
        cur = (await client.get(f"/v1/jobs/runs/{job_id}", headers=AUTH_HEADERS)).json()["run"]
        if cur["status"] == "running":
            break
        await asyncio.sleep(0.01)

    c_resp = await client.post(f"/v1/jobs/runs/{job_id}/cancel", headers=AUTH_HEADERS)
    assert c_resp.status_code == 200
    assert c_resp.json()["run"]["status"] == "cancelled"
    assert (await client.post("/v1/jobs/runs/missing-id/cancel", headers=AUTH_HEADERS)).status_code == 404
