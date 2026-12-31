"""GPU priority queue ordering, mutual exclusion, and Ollama-down error tests."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from atrium.core.llm import LLMClient, LLMUnavailableError, OllamaUnavailableError, Priority
from tests.conftest import make_ollama_transport, make_openai_transport


async def test_high_priority_preempts_queued_low_priority() -> None:
    llm = LLMClient(transport=make_ollama_transport())
    await llm.start()

    execution_order: list[str] = []
    active = 0
    max_active = 0
    holder_started = asyncio.Event()
    release_holder = asyncio.Event()

    async def worker(label: str, priority: Priority, *, hold: bool = False) -> None:
        nonlocal active, max_active
        async with llm.acquire_slot(priority):
            active += 1
            max_active = max(max_active, active)
            execution_order.append(label)
            if hold:
                holder_started.set()
                await release_holder.wait()
            else:
                await asyncio.sleep(0.01)
            active -= 1

    try:
        # Hold the single GPU slot.
        t_hold = asyncio.create_task(worker("holder", Priority.LOW, hold=True))
        await holder_started.wait()

        # Enqueue two LOW jobs first, then a HIGH job.
        t_low1 = asyncio.create_task(worker("low-1", Priority.LOW))
        t_low2 = asyncio.create_task(worker("low-2", Priority.LOW))
        await asyncio.sleep(0.01)
        t_high = asyncio.create_task(worker("high-1", Priority.HIGH))
        await asyncio.sleep(0.01)

        status = llm.queue_status()
        assert status["in_flight"] == 1
        assert status["high"] == 1
        assert status["low"] == 2

        release_holder.set()
        await asyncio.gather(t_hold, t_low1, t_low2, t_high)

        assert max_active == 1
        assert execution_order == ["holder", "high-1", "low-1", "low-2"]
        assert llm.queue_status() == {"high": 0, "low": 0, "in_flight": 0, "total": 0}
    finally:
        await llm.close()


async def test_cancelled_waiter_does_not_block_queue() -> None:
    llm = LLMClient(transport=make_ollama_transport())
    await llm.start()
    try:
        holder_ready = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            async with llm.acquire_slot(Priority.LOW):
                holder_ready.set()
                await release.wait()

        t_hold = asyncio.create_task(hold())
        await holder_ready.wait()

        async def waiter() -> None:
            async with llm.acquire_slot(Priority.HIGH):
                pass

        t_cancel = asyncio.create_task(waiter())
        await asyncio.sleep(0.01)
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel

        acquired = False

        async def next_job() -> None:
            nonlocal acquired
            async with llm.acquire_slot(Priority.LOW):
                acquired = True

        t_next = asyncio.create_task(next_job())
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.gather(t_hold, t_next)
        assert acquired is True
        assert llm.queue_status()["total"] == 0
    finally:
        await llm.close()


async def test_ollama_unavailable_raises_actionable_error() -> None:
    llm = LLMClient(transport=make_ollama_transport(reachable=False))
    await llm.start()
    try:
        with pytest.raises(OllamaUnavailableError, match="llm-ctl on"):
            await llm.ps()
    finally:
        await llm.close()


async def test_openai_url_normalization_and_bearer_auth() -> None:
    seen_paths: list[str] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["reasoning_effort"] == "none"
        assert "think" not in payload
        assert "options" not in payload
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": '<think>hmm</think>\n{"category": "Action"}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    transport = make_openai_transport(expected_api_key="sk-splash", chat_handler=chat_handler)
    llm = LLMClient(
        base_url="http://127.0.0.1:8080/v1",
        api_key="sk-splash",
        provider="openai",
        transport=transport,
    )
    await llm.start()
    try:
        models = await llm.list_models()
        assert models[0]["id"] == "Qwen4-35B-A3B"

        res = await llm.complete_json(
            model="Qwen4-35B-A3B",
            messages=[{"role": "user", "content": "classify"}],
            think=False,
        )
        assert res.content == '{"category": "Action"}'
        assert res.usage == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        assert seen_paths == ["/v1/chat/completions"]
    finally:
        await llm.close()


async def test_max_concurrency_allows_parallel_slots_with_priority() -> None:
    llm = LLMClient(
        base_url="http://127.0.0.1:8080",
        provider="openai",
        max_concurrency=2,
        transport=make_openai_transport(),
    )
    await llm.start()
    try:
        active = 0
        max_active = 0
        both_started = asyncio.Event()
        release = asyncio.Event()
        order: list[str] = []

        async def hold(label: str) -> None:
            nonlocal active, max_active
            async with llm.acquire_slot(Priority.LOW):
                active += 1
                max_active = max(max_active, active)
                if active == 2:
                    both_started.set()
                await release.wait()
                active -= 1
                order.append(label)

        async def queued(label: str, prio: Priority) -> None:
            async with llm.acquire_slot(prio):
                order.append(label)

        t1 = asyncio.create_task(hold("h1"))
        t2 = asyncio.create_task(hold("h2"))
        await both_started.wait()

        t_low = asyncio.create_task(queued("low", Priority.LOW))
        await asyncio.sleep(0.01)
        t_high = asyncio.create_task(queued("high", Priority.HIGH))
        await asyncio.sleep(0.01)

        release.set()
        await asyncio.gather(t1, t2, t_low, t_high)

        assert max_active == 2
        assert order.index("high") < order.index("low")
    finally:
        await llm.close()


async def test_openai_unavailable_omits_llm_ctl_hint() -> None:
    llm = LLMClient(
        base_url="http://127.0.0.1:8080",
        provider="openai",
        transport=make_openai_transport(reachable=False),
    )
    await llm.start()
    try:
        with pytest.raises(LLMUnavailableError) as exc_info:
            await llm.list_models()
        assert "llm-ctl on" not in str(exc_info.value)
    finally:
        await llm.close()


async def test_stream_surfaces_midstream_error_and_thinking_deltas() -> None:
    def chat_handler(request: httpx.Request) -> httpx.Response:
        sse = (
            b'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            b'data: {"error":{"message":"engine crashed"}}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    from atrium.core.llm import LLMRequestError

    llm = LLMClient(
        base_url="http://127.0.0.1:8080",
        provider="openai",
        transport=make_openai_transport(chat_handler=chat_handler),
    )
    await llm.start()
    try:
        events: list[dict] = []
        with pytest.raises(LLMRequestError, match="engine crashed"):
            async for evt in llm.stream_chat_completion(
                model="local",
                messages=[{"role": "user", "content": "hi"}],
            ):
                events.append(evt)
        assert events[0] == {"type": "thinking", "content": "step 1"}
        assert events[1] == {"type": "delta", "content": "hi"}
    finally:
        await llm.close()


async def test_health_probe_skips_api_ps_and_deduplicates_root_aliases() -> None:
    requested_paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "mlx-community/Qwen4-35B-A3B-4bit", "object": "model"},
                        {"id": "local", "object": "model", "root": "mlx-community/Qwen4-35B-A3B-4bit"},
                    ],
                },
            )
        return httpx.Response(404)

    llm = LLMClient(
        base_url="http://127.0.0.1:8080",
        provider="auto",
        transport=httpx.MockTransport(handler),
    )
    await llm.start()
    try:
        probe = await llm.health_probe()
        assert probe["reachable"] is True
        assert probe["provider"] == "openai"
        assert probe["available_models_count"] == 1
        assert [m["name"] for m in probe["loaded_models"]] == ["mlx-community/Qwen4-35B-A3B-4bit"]
        assert "/api/ps" not in requested_paths
    finally:
        await llm.close()
