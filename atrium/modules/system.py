"""Reference Atrium module (`system`) exposing read-only diagnostic tools."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from atrium.core.llm import LLMClient
from atrium.core.registry import AtriumModule, ResourceDef, ToolDef
from atrium.core.system_info import get_host_summary


class SystemModule(AtriumModule):
    """Reference module proving end-to-end tool registration and execution."""

    name = "system"
    description = "Read-only host clock, uptime, memory/disk, and LLM status tools."

    def __init__(self, llm: LLMClient, started_at_monotonic: float) -> None:
        self._llm = llm
        self._started_at_monotonic = started_at_monotonic

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef(
                module=self.name,
                name="get_server_status",
                description=(
                    "Return Atrium server uptime, LLM backend reachability, currently loaded "
                    "models, GPU queue depth, and Mac memory/disk summary."
                ),
                parameters={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                handler=self._get_server_status,
                read_only=True,
            ),
            ToolDef(
                module=self.name,
                name="get_current_time",
                description="Return the current date and time in UTC or an optional IANA timezone.",
                parameters={
                    "type": "object",
                    "properties": {
                        "timezone": {
                            "type": "string",
                            "description": "Optional IANA timezone name (e.g. 'Asia/Singapore', 'UTC').",
                        }
                    },
                    "additionalProperties": False,
                },
                handler=self._get_current_time,
                read_only=True,
            ),
        ]

    def resources(self) -> list[ResourceDef]:
        return [
            ResourceDef(
                uri="atrium://system/status",
                name="System Status",
                description="Current Atrium uptime, host memory/disk summary, LLM status, and GPU queue depth.",
                handler=lambda: self._get_server_status({}),
            )
        ]

    async def _get_server_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        probe = await self._llm.health_probe()
        return {
            "status": "ok" if probe["reachable"] else "degraded",
            "host": get_host_summary(self._started_at_monotonic),
            "llm": probe,
            # Backward-compatible alias.
            "ollama": probe,
            "queue_depth": self._llm.queue_status(),
        }

    async def _get_current_time(self, args: dict[str, Any]) -> dict[str, Any]:
        tz_name = (args.get("timezone") or "UTC").strip()
        try:
            tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            tz = timezone.utc
            tz_name = "UTC"
        now = datetime.now(tz)
        return {
            "timezone": tz_name,
            "iso": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "weekday": now.strftime("%A"),
        }
