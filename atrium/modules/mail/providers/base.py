"""Base types, protocol, HTML-to-text cleaner, and truncation for read-only mail providers."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlparse


class MailProviderError(RuntimeError):
    """Raised when a mail provider fails to authenticate, fetch, file, or draft messages."""


@dataclass(frozen=True)
class RawMessage:
    """Normalized email payload passed to the local rule engine and triage model."""

    external_id: str
    sender: str
    subject: str
    body_text: str
    received_at: str | None = None
    internet_msg_id: str | None = None
    snippet: str = ""
    sender_email: str | None = None
    sender_domain: str | None = None
    is_bulk: bool = False
    unsubscribe_url: str | None = None
    uidvalidity: int | None = None


@dataclass(frozen=True)
class FetchResult:
    """Incremental fetch result containing messages and updated provider cursor."""

    messages: list[RawMessage] = field(default_factory=list)
    cursor: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FilingAction:
    """Deterministic filing action planned for a single triaged email."""

    label: str
    folder_name: str
    archive_from_inbox: bool
    mark_read: bool
    next_status: str
    apply_external: bool = True


@dataclass(frozen=True)
class FilingResult:
    """Outcome of applying a FilingAction on a provider mailbox."""

    status: str
    folder_ids: dict[str, str] | None = None
    moved_external_id: str | None = None


@dataclass(frozen=True)
class DraftResult:
    """Outcome of creating/updating a draft in the provider's Drafts folder (never sent)."""

    provider_draft_id: str | None = None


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


_ANGLE_TOKEN_RE = re.compile(r"<([^>]+)>")
_HTTPS_TOKEN_RE = re.compile(r"https://[^\s<>,;\"']+", re.IGNORECASE)


def parse_sender_identity(sender: str | None) -> tuple[str | None, str | None]:
    """Extract normalized `(sender_email, sender_domain)` from a raw From header."""
    if not sender:
        return None, None
    _name, addr = parseaddr(sender)
    cleaned = (addr or "").strip().lower()
    if "@" not in cleaned:
        return None, None
    local, _, domain = cleaned.rpartition("@")
    if not local or not domain:
        return None, None
    return f"{local}@{domain}", domain


def _validate_https_url(candidate: str) -> str | None:
    raw = candidate.strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return None
    return raw


def extract_https_unsubscribe(header_value: str | None) -> str | None:
    """Return the first valid `https://` URL from a `List-Unsubscribe` header.

    Strictly rejects `mailto:`, `http:`, `javascript:`, and any other scheme.
    """
    if not header_value:
        return None
    for token in _ANGLE_TOKEN_RE.findall(header_value):
        valid = _validate_https_url(token)
        if valid:
            return valid
    for token in _HTTPS_TOKEN_RE.findall(header_value):
        valid = _validate_https_url(token)
        if valid:
            return valid
    return None


def detect_bulk_headers(
    *,
    list_unsubscribe: str | None = None,
    precedence: str | None = None,
    auto_submitted: str | None = None,
) -> bool:
    """Detect bulk/automated mail signals from standard RFC headers."""
    if list_unsubscribe and list_unsubscribe.strip():
        return True
    if precedence and precedence.strip().lower() in {"bulk", "list", "junk"}:
        return True
    if auto_submitted and auto_submitted.strip().lower() not in {"", "no"}:
        return True
    return False
