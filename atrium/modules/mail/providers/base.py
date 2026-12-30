"""Base types, protocol, HTML-to-text cleaner, and truncation for read-only mail providers."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Protocol, runtime_checkable


class MailProviderError(RuntimeError):
    """Raised when a mail provider fails to authenticate or fetch messages."""


@dataclass(frozen=True)
class RawMessage:
    """Normalized read-only email payload passed to the local triage model."""

    external_id: str
    sender: str
    subject: str
    body_text: str
    received_at: str | None = None
    internet_msg_id: str | None = None
    snippet: str = ""


@dataclass(frozen=True)
class FetchResult:
    """Incremental fetch result containing messages and updated provider cursor."""

    messages: list[RawMessage] = field(default_factory=list)
    cursor: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MailProvider(Protocol):
    """Read-only mail provider protocol."""

    async def fetch_messages(
        self,
        *,
        cursor: dict[str, Any],
        lookback_days: int,
        max_messages: int,
        max_body_chars: int,
    ) -> FetchResult:
        """Fetch new unread/recent messages without mutating mailbox state."""
        ...


class _HTMLTextExtractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "head", "noscript"}
    _BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def html_to_plain_text(raw_html: str) -> str:
    """Convert HTML email content into clean, readable plain text."""
    if not raw_html:
        return ""
    parser = _HTMLTextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
        text = parser.get_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", raw_html)
    text = html.unescape(text)
    return normalize_whitespace(text)


def normalize_whitespace(text: str) -> str:
    """Collapse excessive whitespace and blank lines."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def clean_and_truncate(text: str, *, is_html: bool = False, max_chars: int = 1500) -> str:
    """Clean text/HTML body and truncate cleanly to `max_chars`."""
    cleaned = html_to_plain_text(text) if is_html else normalize_whitespace(text)
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 1)].rstrip() + "…"


def make_snippet(body_text: str, max_chars: int = 240) -> str:
    """Build a single-line preview snippet from cleaned plain-text body."""
    flat = re.sub(r"\s+", " ", body_text).strip()
    if len(flat) <= max_chars:
        return flat
    return flat[: max(0, max_chars - 1)].rstrip() + "…"
