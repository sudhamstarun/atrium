"""Async OpenAI-compatible LLM client with a HIGH/LOW priority queue.

Supports Splash, Ollama, and remote OpenAI-compatible `/v1` endpoints while
preserving optional Ollama `/api/ps` and `/api/chat` support.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", flags=re.DOTALL)


class Priority(IntEnum):
    """GPU lane priority (lower numeric value executes first)."""

    HIGH = 0  # Interactive chat / Android / coding
    LOW = 1  # Background jobs (doc indexing, inbox triage, digests)


class LLMUnavailableError(RuntimeError):
    """Raised when the configured LLM server cannot be reached."""


class LLMRequestError(RuntimeError):
    """Raised when the LLM server returns a non-2xx HTTP error or malformed stream."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# Backward-compatible exception aliases.
OllamaUnavailableError = LLMUnavailableError
OllamaRequestError = LLMRequestError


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


def _split_base_url(base_url: str) -> tuple[str, str]:
    """Return `(root_url, v1_url)` without creating `/v1/v1` paths."""
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/v1"):
        return cleaned[:-3], cleaned
    return cleaned, f"{cleaned}/v1"


def _strip_think_blocks(text: str) -> str:
    """Remove leading or inline `<think>...</think>` blocks from JSON completions."""
    if "<think>" not in text:
        return text
    return _THINK_BLOCK_RE.sub("", text).strip()


class LLMClient:
    """Wraps OpenAI-compatible `/v1` APIs with optional Ollama native endpoints.

    Limits concurrent in-flight inference requests to `max_concurrency` and always
    dispatches `HIGH`-priority interactive requests ahead of `LOW`-priority jobs.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 120.0,
        *,
        api_key: str | None = None,
        provider: Literal["auto", "openai", "ollama"] = "auto",
        max_concurrency: int = 1,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._root_url, self._v1_url = _split_base_url(self.base_url)
        self.timeout_seconds = timeout_seconds
        self.api_key = api_key.strip() if api_key else None
        self.provider: Literal["auto", "openai", "ollama"] = provider
        self.max_concurrency = max(1, int(max_concurrency))
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

        # Priority queue state
        self._queue: asyncio.PriorityQueue[tuple[int, int, _SlotWaiter]] = asyncio.PriorityQueue()
        self._seq = 0
        self._in_flight = 0
        self._queued_high = 0
        self._queued_low = 0
        self._lock = asyncio.Lock()

    @property
    def _is_ollama_mode(self) -> bool:
        if self.provider == "ollama":
            return True
        if self.provider == "openai":
            return False
        parsed = urlparse(self._root_url)
        return parsed.port == 11434

    async def start(self) -> None:
        if self._client is None:
            timeout = httpx.Timeout(
                connect=5.0,
                read=self.timeout_seconds,
                write=30.0,
                pool=5.0,
            )
            headers: dict[str, str] = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._client = httpx.AsyncClient(
                timeout=timeout,
                headers=headers or None,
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
            "in_flight": self._in_flight,
            "total": self._queued_high + self._queued_low + self._in_flight,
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
        """Grant GPU slots to the highest-priority non-cancelled waiters."""
        while self._in_flight < self.max_concurrency and not self._queue.empty():
            _, _, waiter = self._queue.get_nowait()
            self._dec_queued(waiter.priority)
            if waiter.cancelled or waiter.future.done():
                continue
            self._in_flight += 1
            waiter.future.set_result(None)

    @asynccontextmanager
    async def acquire_slot(self, priority: Priority = Priority.HIGH) -> AsyncIterator[None]:
        """Acquire a GPU slot respecting priority order and `max_concurrency`."""
        loop = asyncio.get_running_loop()
        waiter: _SlotWaiter | None = None
        async with self._lock:
            if self._in_flight < self.max_concurrency and self._queue.empty():
                self._in_flight += 1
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
                        self._in_flight = max(0, self._in_flight - 1)
                        self._grant_next_locked()
                raise

        try:
            yield
        finally:
            async with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
                self._grant_next_locked()

    def _unavailable_message(self) -> str:
        parsed = urlparse(self._root_url)
        is_loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if self._is_ollama_mode and is_loopback:
            return (
                f"LLM server (Ollama) is unreachable at {self.base_url}. "
                "Start it via `llm-ctl on` and retry."
            )
        return (
            f"LLM server is unreachable at {self.base_url}. "
            "Start your inference server and retry."
        )

    async def list_models(self) -> list[dict[str, Any]]:
        """Query OpenAI-compatible `GET /v1/models` for available models."""
        try:
            resp = await self.client.get(f"{self._v1_url}/models", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            raw_models = data.get("data", []) if isinstance(data, dict) else []
            return list(raw_models) if isinstance(raw_models, list) else []
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise LLMUnavailableError(self._unavailable_message()) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMRequestError(f"LLM /v1/models error: {exc}") from exc

    async def ps(self) -> list[dict[str, Any]]:
        """Query native Ollama `/api/ps` for currently loaded models."""
        try:
            resp = await self.client.get(f"{self._root_url}/api/ps", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            return list(data.get("models", []))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise LLMUnavailableError(self._unavailable_message()) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMRequestError(f"LLM /api/ps error: {exc}") from exc

    async def tags(self) -> list[dict[str, Any]]:
        """Query native Ollama `/api/tags` for available local models."""
        try:
            resp = await self.client.get(f"{self._root_url}/api/tags", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            return list(data.get("models", []))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise LLMUnavailableError(self._unavailable_message()) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMRequestError(f"LLM /api/tags error: {exc}") from exc

    async def health_probe(self) -> dict[str, Any]:
        """Non-raising health check using `/v1/models` with optional Ollama `/api/ps`."""
        try:
            models_data = await self.list_models()
        except (LLMUnavailableError, LLMRequestError) as exc:
            return {
                "reachable": False,
                "url": self.base_url,
                "provider": "ollama" if self._is_ollama_mode else "openai",
                "loaded_models": [],
                "available_models_count": 0,
                "error": str(exc),
            }

        loaded_models: list[dict[str, Any]] = []
        detected_provider = "ollama" if self._is_ollama_mode else "openai"

        if self._is_ollama_mode:
            try:
                resp = await self.client.get(f"{self._root_url}/api/ps", timeout=2.0)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_loaded = data.get("models")
                    if isinstance(raw_loaded, list):
                        detected_provider = "ollama"
                        loaded_models = [
                            {
                                "name": m.get("name") or m.get("model"),
                                "size_vram": m.get("size_vram"),
                                "size": m.get("size"),
                                "expires_at": m.get("expires_at"),
                            }
                            for m in raw_loaded
                            if isinstance(m, dict)
                        ]
            except (httpx.HTTPError, ValueError):
                # Optional enrichment; ignore when the server is not Ollama.
                pass

        # Skip Splash alias records (those carrying `root`) so aliases are not double-counted.
        primary_models = [
            item for item in models_data if isinstance(item, dict) and not item.get("root")
        ]
        if not primary_models:
            primary_models = [item for item in models_data if isinstance(item, dict)]

        if not loaded_models:
            for item in primary_models:
                status_info = item.get("status")
                if isinstance(status_info, dict) and status_info.get("value") == "loaded":
                    loaded_models.append(
                        {
                            "name": item.get("id") or item.get("name"),
                            "size_vram": None,
                            "size": None,
                            "expires_at": None,
                        }
                    )
            if not loaded_models and detected_provider == "openai":
                for item in primary_models:
                    model_id = item.get("id") or item.get("name")
                    if model_id:
                        loaded_models.append(
                            {
                                "name": model_id,
                                "size_vram": None,
                                "size": None,
                                "expires_at": None,
                            }
                        )

        return {
            "reachable": True,
            "url": self.base_url,
            "provider": detected_provider,
            "loaded_models": loaded_models,
            "available_models_count": len(primary_models),
            "error": None,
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
            if self._is_ollama_mode:
                payload["think"] = think
            elif think is False:
                payload["reasoning_effort"] = "none"

        async with self.acquire_slot(priority):
            content_parts: list[str] = []
            tool_calls_acc: dict[int, dict[str, Any]] = {}
            finish_reason: str | None = None
            usage: dict[str, int] | None = None

            try:
                async with self.client.stream(
                    "POST",
                    f"{self._v1_url}/chat/completions",
                    json=payload,
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", errors="replace")
                        raise LLMRequestError(
                            f"LLM server returned HTTP {response.status_code}: {body[:300]}",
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
                            logger.warning("Ignoring malformed LLM SSE chunk: %r", data_str[:200])
                            continue

                        if isinstance(chunk, dict) and chunk.get("error"):
                            err = chunk["error"]
                            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                            raise LLMRequestError(f"LLM stream error: {msg}")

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
                        reasoning_chunk = delta.get("reasoning_content")
                        if reasoning_chunk:
                            yield {"type": "thinking", "content": reasoning_chunk}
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
                raise LLMUnavailableError(self._unavailable_message()) from exc
            except httpx.ReadTimeout as exc:
                raise LLMRequestError(
                    f"LLM stream timed out after {self.timeout_seconds}s."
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
        if not self._is_ollama_mode and final.content:
            final.content = _strip_think_blocks(final.content)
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
                resp = await self.client.post(f"{self._root_url}/api/chat", json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise LLMUnavailableError(self._unavailable_message()) from exc
            except httpx.ReadTimeout as exc:
                raise LLMRequestError(
                    f"LLM native chat timed out after {self.timeout_seconds}s."
                ) from exc

            if resp.status_code >= 400:
                detail = resp.text[:400]
                raise LLMRequestError(
                    f"LLM server returned HTTP {resp.status_code}: {detail}",
                    status_code=resp.status_code,
                )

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

    async def complete_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        priority: Priority = Priority.LOW,
        temperature: float = 0.0,
        think: bool | None = None,
        num_ctx: int | None = None,
        num_predict: int | None = None,
    ) -> StreamResult:
        """Run a non-streaming JSON completion via Ollama `/api/chat` or OpenAI `/v1/chat/completions`."""
        if self._is_ollama_mode:
            return await self.complete_native_chat(
                model=model,
                messages=messages,
                priority=priority,
                temperature=temperature,
                format="json",
                think=think,
                num_ctx=num_ctx,
                num_predict=num_predict,
            )

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        if num_predict is not None:
            payload["max_tokens"] = num_predict
        if think is False:
            payload["reasoning_effort"] = "none"

        async with self.acquire_slot(priority):
            try:
                resp = await self.client.post(f"{self._v1_url}/chat/completions", json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise LLMUnavailableError(self._unavailable_message()) from exc
            except httpx.ReadTimeout as exc:
                raise LLMRequestError(
                    f"LLM JSON completion timed out after {self.timeout_seconds}s."
                ) from exc

            if resp.status_code >= 400:
                detail = resp.text[:400]
                raise LLMRequestError(
                    f"LLM server returned HTTP {resp.status_code}: {detail}",
                    status_code=resp.status_code,
                )

            data = resp.json()
            choices = data.get("choices") or []
            choice = choices[0] if choices else {}
            msg = choice.get("message") or {}
            content = _strip_think_blocks(str(msg.get("content") or ""))
            usage: dict[str, int] | None = None
            if data.get("usage"):
                raw_usage = data["usage"]
                usage = {
                    "prompt_tokens": int(raw_usage.get("prompt_tokens", 0)),
                    "completion_tokens": int(raw_usage.get("completion_tokens", 0)),
                    "total_tokens": int(raw_usage.get("total_tokens", 0)),
                }
            return StreamResult(
                content=content,
                tool_calls=[],
                finish_reason=choice.get("finish_reason"),
                usage=usage,
            )
