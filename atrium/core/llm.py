"""Async Ollama client with a serialized HIGH/LOW GPU priority queue.

Designed specifically for Apple Silicon `llm-ctl` / Ollama constraints:
  OLLAMA_NUM_PARALLEL=1
  OLLAMA_MAX_LOADED_MODELS=1
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class Priority(IntEnum):
    """GPU lane priority (lower numeric value executes first)."""

    HIGH = 0  # Interactive chat / Android / coding
    LOW = 1  # Background jobs (doc indexing, inbox triage, digests)


class OllamaUnavailableError(RuntimeError):
    """Raised when Ollama / llm-ctl cannot be reached."""


class OllamaRequestError(RuntimeError):
    """Raised when Ollama returns a non-2xx HTTP error or malformed stream."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class _SlotWaiter:
    priority: Priority
    seq: int
    future: asyncio.Future[None]
    cancelled: bool = False


@dataclass
class StreamResult:
    """Final aggregated result emitted at the end of a streamed chat completion."""

    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, int] | None = None


class LLMClient:
    """Wraps Ollama's OpenAI-compatible `/v1` API and native `/api/ps`, `/api/tags`.

    Guarantees at most one in-flight inference request at a time, with `HIGH`-priority
    interactive requests always preempting queued `LOW`-priority background jobs.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

        # Priority queue state
        self._queue: asyncio.PriorityQueue[tuple[int, int, _SlotWaiter]] = asyncio.PriorityQueue()
        self._seq = 0
        self._in_flight = False
        self._queued_high = 0
        self._queued_low = 0
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._client is None:
            timeout = httpx.Timeout(
                connect=5.0,
                read=self.timeout_seconds,
                write=30.0,
                pool=5.0,
            )
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=timeout,
                transport=self._transport,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("LLMClient has not been started.")
        return self._client

    def queue_status(self) -> dict[str, int]:
        return {
            "high": self._queued_high,
            "low": self._queued_low,
            "in_flight": 1 if self._in_flight else 0,
            "total": self._queued_high + self._queued_low + (1 if self._in_flight else 0),
        }

    def _inc_queued(self, priority: Priority) -> None:
        if priority == Priority.HIGH:
            self._queued_high += 1
        else:
            self._queued_low += 1

    def _dec_queued(self, priority: Priority) -> None:
        if priority == Priority.HIGH:
            self._queued_high = max(0, self._queued_high - 1)
        else:
            self._queued_low = max(0, self._queued_low - 1)

    def _grant_next_locked(self) -> None:
        """Grant the GPU slot to the highest-priority non-cancelled waiter, if any."""
        if self._in_flight:
            return
        while not self._queue.empty():
            _, _, waiter = self._queue.get_nowait()
            self._dec_queued(waiter.priority)
            if waiter.cancelled or waiter.future.done():
                continue
            self._in_flight = True
            waiter.future.set_result(None)
            return

    @asynccontextmanager
    async def acquire_slot(self, priority: Priority = Priority.HIGH) -> AsyncIterator[None]:
        """Acquire exclusive access to the Ollama GPU lane respecting priority order."""
        loop = asyncio.get_running_loop()
        waiter: _SlotWaiter | None = None
        async with self._lock:
            if not self._in_flight and self._queue.empty():
                self._in_flight = True
            else:
                self._seq += 1
                waiter = _SlotWaiter(
                    priority=priority,
                    seq=self._seq,
                    future=loop.create_future(),
                )
                self._inc_queued(priority)
                self._queue.put_nowait((int(priority), waiter.seq, waiter))

        if waiter is not None:
            try:
                await waiter.future
            except BaseException:
                async with self._lock:
                    waiter.cancelled = True
                    if waiter.future.done() and not waiter.future.cancelled():
                        # Slot was granted just as we were cancelled; pass it on.
                        self._in_flight = False
                        self._grant_next_locked()
                raise

        try:
            yield
        finally:
            async with self._lock:
                self._in_flight = False
                self._grant_next_locked()

    def _unavailable_message(self) -> str:
        return (
            f"Ollama is unreachable at {self.base_url}. "
            "Start it via `llm-ctl on` and retry."
        )

    async def ps(self) -> list[dict[str, Any]]:
        """Query native Ollama `/api/ps` for currently loaded models."""
        try:
            resp = await self.client.get("/api/ps", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            return list(data.get("models", []))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise OllamaUnavailableError(self._unavailable_message()) from exc
        except httpx.HTTPError as exc:
            raise OllamaRequestError(f"Ollama /api/ps error: {exc}") from exc

    async def tags(self) -> list[dict[str, Any]]:
        """Query native Ollama `/api/tags` for available local models."""
        try:
            resp = await self.client.get("/api/tags", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            return list(data.get("models", []))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise OllamaUnavailableError(self._unavailable_message()) from exc
        except httpx.HTTPError as exc:
            raise OllamaRequestError(f"Ollama /api/tags error: {exc}") from exc

    async def health_probe(self) -> dict[str, Any]:
        """Non-raising health check against Ollama `/api/ps` and `/api/tags`."""
        try:
            loaded_raw, available_raw = await asyncio.gather(self.ps(), self.tags())
            loaded_models = [
                {
                    "name": m.get("name") or m.get("model"),
                    "size_vram": m.get("size_vram"),
                    "size": m.get("size"),
                    "expires_at": m.get("expires_at"),
                }
                for m in loaded_raw
            ]
            return {
                "reachable": True,
                "url": self.base_url,
                "loaded_models": loaded_models,
                "available_models_count": len(available_raw),
                "error": None,
            }
        except (OllamaUnavailableError, OllamaRequestError) as exc:
            return {
                "reachable": False,
                "url": self.base_url,
                "loaded_models": [],
                "available_models_count": 0,
                "error": str(exc),
            }

    async def stream_chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        priority: Priority = Priority.HIGH,
        temperature: float | None = None,
        response_format: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream a single `/v1/chat/completions` turn inside the priority GPU slot.

        Yields dicts with:
          - `{"type": "delta", "content": "..."}`
          - `{"type": "result", "result": StreamResult(...)}` (final event)
        """
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if temperature is not None:
            payload["temperature"] = temperature
        if response_format is not None:
            payload["response_format"] = response_format
        if think is not None:
            payload["think"] = think

        async with self.acquire_slot(priority):
            content_parts: list[str] = []
            tool_calls_acc: dict[int, dict[str, Any]] = {}
            finish_reason: str | None = None
            usage: dict[str, int] | None = None

            try:
                async with self.client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json=payload,
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", errors="replace")
                        raise OllamaRequestError(
                            f"Ollama returned HTTP {response.status_code}: {body[:300]}",
                            status_code=response.status_code,
                        )

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            logger.warning("Ignoring malformed Ollama SSE chunk: %r", data_str[:200])
                            continue

                        if chunk.get("usage"):
                            raw_usage = chunk["usage"]
                            usage = {
                                "prompt_tokens": int(raw_usage.get("prompt_tokens", 0)),
                                "completion_tokens": int(raw_usage.get("completion_tokens", 0)),
                                "total_tokens": int(raw_usage.get("total_tokens", 0)),
                            }

                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0]
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]

                        delta = choice.get("delta") or {}
                        text_chunk = delta.get("content")
                        if text_chunk:
                            content_parts.append(text_chunk)
                            yield {"type": "delta", "content": text_chunk}

                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            entry = tool_calls_acc.setdefault(
                                idx,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc_delta.get("id"):
                                entry["id"] = tc_delta["id"]
                            if tc_delta.get("type"):
                                entry["type"] = tc_delta["type"]
                            fn_delta = tc_delta.get("function") or {}
                            if fn_delta.get("name"):
                                entry["function"]["name"] += fn_delta["name"]
                            if fn_delta.get("arguments"):
                                entry["function"]["arguments"] += fn_delta["arguments"]
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise OllamaUnavailableError(self._unavailable_message()) from exc
            except httpx.ReadTimeout as exc:
                raise OllamaRequestError(
                    f"Ollama stream timed out after {self.timeout_seconds}s."
                ) from exc

            tool_calls = [tool_calls_acc[i] for i in sorted(tool_calls_acc)]
            for idx, tc in enumerate(tool_calls):
                if not tc["id"]:
                    tc["id"] = f"call_{idx}"

            yield {
                "type": "result",
                "result": StreamResult(
                    content="".join(content_parts),
                    tool_calls=tool_calls,
                    finish_reason=finish_reason,
                    usage=usage,
                ),
            }

    async def complete_chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        priority: Priority = Priority.LOW,
        temperature: float | None = None,
        response_format: dict[str, Any] | None = None,
        think: bool | None = None,
    ) -> StreamResult:
        """Convenience non-streaming wrapper (used primarily by background jobs)."""
        final = StreamResult()
        async for event in self.stream_chat_completion(
            model=model,
            messages=messages,
            tools=tools,
            priority=priority,
            temperature=temperature,
            response_format=response_format,
            think=think,
        ):
            if event["type"] == "result":
                final = event["result"]
        return final

    async def complete_native_chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        priority: Priority = Priority.LOW,
        temperature: float | None = None,
        format: str | dict[str, Any] | None = "json",
        think: bool | None = None,
        num_ctx: int | None = None,
        num_predict: int | None = None,
    ) -> StreamResult:
        """Non-streaming call to Ollama native `/api/chat` (honors `think` and `options.num_ctx`)."""
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if format is not None:
            payload["format"] = format
        if think is not None:
            payload["think"] = think
        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        if num_ctx is not None:
            options["num_ctx"] = num_ctx
        if num_predict is not None:
            options["num_predict"] = num_predict
        if options:
            payload["options"] = options

        async with self.acquire_slot(priority):
            try:
                resp = await self.client.post("/api/chat", json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise OllamaUnavailableError(self._unavailable_message()) from exc
            except httpx.ReadTimeout as exc:
                raise OllamaRequestError(
                    f"Ollama native chat timed out after {self.timeout_seconds}s."
                ) from exc

            if resp.status_code >= 400:
                detail = resp.text[:400]
                raise OllamaRequestError(f"Ollama returned HTTP {resp.status_code}: {detail}")

            data = resp.json()
            msg = data.get("message") or {}
            content = str(msg.get("content") or "")
            usage: dict[str, int] | None = None
            if data.get("prompt_eval_count") is not None or data.get("eval_count") is not None:
                p_tok = int(data.get("prompt_eval_count") or 0)
                c_tok = int(data.get("eval_count") or 0)
                usage = {
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "total_tokens": p_tok + c_tok,
                }
            return StreamResult(
                content=content,
                tool_calls=[],
                finish_reason=data.get("done_reason"),
                usage=usage,
            )
