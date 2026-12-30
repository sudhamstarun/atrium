"""GPU priority queue ordering, mutual exclusion, and Ollama-down error tests."""

from __future__ import annotations

import asyncio

import pytest

from atrium.core.llm import LLMClient, OllamaUnavailableError, Priority
from tests.conftest import make_ollama_transport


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
