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


_FONT_SIZE_RE = re.compile(r"font-size\s*:\s*([0-9]*\.?[0-9]+)\s*(px|pt|em|rem|%)?", re.IGNORECASE)
_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?(?:\s*;|\s*$)|"
    r"(?:text-indent|left|top|margin-left)\s*:\s*-\d{3,}(?:px|pt|em|rem))",
    re.IGNORECASE,
)


class _HTMLTextExtractor(HTMLParser):
    """HTML-to-plain-text extractor that strips scripts/styles and hidden prompt-injection text."""

    _SKIP_TAGS = {"script", "style", "head", "noscript"}
    _VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    _BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        # Stack of (tag, hard_hidden, zero_font_hidden)
        self._stack: list[tuple[str, bool, bool]] = []

    def _is_suppressed(self) -> bool:
        if not self._stack:
            return False
        if any(hard for _, hard, _ in self._stack):
            return True
        return self._stack[-1][2]

    @staticmethod
    def _classify_visibility(
        tag: str,
        attrs: list[tuple[str, str | None]],
        parent_hard: bool,
        parent_zero_font: bool,
    ) -> tuple[bool, bool]:
        if parent_hard or tag in _HTMLTextExtractor._SKIP_TAGS:
            return True, False

        hard_hidden = False
        zero_font = parent_zero_font
        for name, value in attrs:
            key = (name or "").lower()
            val = (value or "").strip()
            if key == "hidden":
                hard_hidden = True
            elif key == "aria-hidden" and val.lower() == "true":
                hard_hidden = True
            elif key == "style" and val:
                if _HIDDEN_STYLE_RE.search(val):
                    hard_hidden = True
                match = _FONT_SIZE_RE.search(val)
                if match:
                    size = float(match.group(1))
                    unit = (match.group(2) or "px").lower()
                    if size == 0.0 or (unit in {"px", "pt"} and size <= 1.0):
                        zero_font = True
                    else:
                        # Explicit readable font-size restores visibility inside layout cells.
                        zero_font = False
        return hard_hidden, zero_font

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in self._VOID_TAGS:
            if not self._is_suppressed() and low in self._BLOCK_TAGS:
                self._parts.append("\n")
            return

        parent_hard = self._stack[-1][1] if self._stack else False
        parent_zero_font = self._stack[-1][2] if self._stack else False
        hard_hidden, zero_font = self._classify_visibility(low, attrs, parent_hard, parent_zero_font)
        self._stack.append((low, hard_hidden, zero_font))

        if not self._is_suppressed() and low in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in self._VOID_TAGS:
            return
        if not self._is_suppressed() and low in self._BLOCK_TAGS:
            self._parts.append("\n")
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == low:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if not self._is_suppressed() and data:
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
