"""Base types, protocol, HTML-to-text cleaner, and truncation for read-only mail providers."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlparse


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
    reply_to: str | None = None
    to_addresses: str | None = None
    cc_addresses: str | None = None
    web_link: str | None = None
    has_attachments: bool = False
    attachments: list[dict[str, Any]] = field(default_factory=list)
    is_bulk: bool = False
    unsubscribe_url: str | None = None
    uidvalidity: int | None = None
    in_reply_to: str | None = None
    references: str | None = None
    thread_root_id: str | None = None


@dataclass(frozen=True)
class FolderInfo:
    """Normalized mailbox folder/label metadata for live folder listing."""

    name: str
    role: str = "custom"  # inbox, sent, drafts, archive, trash, junk, atrium, custom
    total_count: int = 0
    unread_count: int = 0
    folder_id: str | None = None


@dataclass(frozen=True)
class LiveMessageSummary:
    """Lightweight live mailbox search result across IMAP or Graph."""

    message_ref: str
    folder: str
    sender: str
    subject: str
    received_at: str | None = None
    to_addresses: str | None = None
    snippet: str = ""
    unread: bool = False
    flagged: bool = False
    has_attachments: bool = False
    categories: list[str] = field(default_factory=list)
    internet_msg_id: str | None = None
    thread_root_id: str | None = None


@dataclass(frozen=True)
class LiveMessageDetail:
    """Full live message details returned by `fetch_message`."""

    message_ref: str
    folder: str
    sender: str
    subject: str
    body_text: str
    received_at: str | None = None
    sender_email: str | None = None
    reply_to: str | None = None
    to_addresses: str | None = None
    cc_addresses: str | None = None
    internet_msg_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    thread_root_id: str | None = None
    unread: bool = False
    flagged: bool = False
    has_attachments: bool = False
    attachments: list[dict[str, Any]] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    web_link: str | None = None
    is_bulk: bool = False
    body_truncated: bool = False


@dataclass(frozen=True)
class AttachmentPayload:
    """Raw attachment bytes & declared metadata fetched from a live provider."""

    index: int
    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class SentContactEntry:
    """Recipient or Message-ID observed in the user's Sent mail."""

    email: str
    display_name: str | None = None
    sent_at: str | None = None
    internet_msg_id: str | None = None


@dataclass(frozen=True)
class DraftTriggerMessage:
    """Message discovered in the `Atrium/Draft` action drop-box folder."""

    message_ref: str
    folder: str
    external_id: str
    internet_msg_id: str | None = None
    sender: str = ""
    subject: str = ""
    uidvalidity: int | None = None


@dataclass(frozen=True)
class FetchResult:
    """Incremental fetch result containing messages and updated provider cursor."""

    messages: list[RawMessage] = field(default_factory=list)
    cursor: dict[str, Any] = field(default_factory=dict)
    removed_external_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FilingAction:
    """Deterministic filing action planned for a single triaged email."""

    label: str
    folder_name: str
    archive_from_inbox: bool
    mark_read: bool
    next_status: str
    apply_external: bool = True
    flag_important: bool = False
    category_color: str | None = None
    parent_folder: str | None = None
    child_folder: str | None = None
    nested_folder: bool = False
    previous_label: str | None = None
    internet_msg_id: str | None = None


@dataclass(frozen=True)
class FilingResult:
    """Outcome of applying a FilingAction on a provider mailbox."""

    status: str
    folder_ids: dict[str, str] | None = None
    moved_external_id: str | None = None
    master_categories_synced: bool | None = None


@dataclass(frozen=True)
class FolderFeedbackMove:
    """Detected manual user move into an Atrium folder/category inside Apple Mail or Outlook."""

    item_id: str
    new_category: str
    new_label: str
    moved_external_id: str | None = None
    message_ref: str | None = None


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
_STYLE_BLOCK_RE = re.compile(r"<style[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _is_hidden_css_declaration(decls: str) -> bool:
    if not decls:
        return False
    if _HIDDEN_STYLE_RE.search(decls):
        return True
    match = _FONT_SIZE_RE.search(decls)
    if match:
        size = float(match.group(1))
        unit = (match.group(2) or "px").lower()
        if size == 0.0 or (unit in {"px", "pt"} and size <= 1.0):
            return True
    return False


def _parse_hidden_selectors(raw_html: str) -> tuple[set[str], set[str], set[str]]:
    """Extract hidden `.class`, `#id`, and simple tag selectors from `<style>` blocks."""
    hidden_classes: set[str] = set()
    hidden_ids: set[str] = set()
    hidden_tags: set[str] = set()

    for block in _STYLE_BLOCK_RE.findall(raw_html):
        cleaned = _CSS_COMMENT_RE.sub("", block)
        for selector_group, decls in _CSS_RULE_RE.findall(cleaned):
            if not _is_hidden_css_declaration(decls):
                continue
            for raw_sel in selector_group.split(","):
                sel = raw_sel.strip().lower()
                if not sel or ":" in sel or " " in sel or ">" in sel or "+" in sel or "~" in sel:
                    continue
                if sel.startswith(".") and len(sel) > 1:
                    hidden_classes.add(sel[1:])
                elif sel.startswith("#") and len(sel) > 1:
                    hidden_ids.add(sel[1:])
                elif re.fullmatch(r"[a-z][a-z0-9-]*", sel):
                    hidden_tags.add(sel)
    return hidden_classes, hidden_ids, hidden_tags


class _HTMLTextExtractor(HTMLParser):
    """HTML-to-plain-text extractor that strips scripts/styles and hidden prompt-injection text."""

    _SKIP_TAGS = {"script", "style", "head", "noscript"}
    _VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    _BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(
        self,
        *,
        hidden_classes: set[str] | None = None,
        hidden_ids: set[str] | None = None,
        hidden_tags: set[str] | None = None,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._hidden_classes = hidden_classes or set()
        self._hidden_ids = hidden_ids or set()
        self._hidden_tags = hidden_tags or set()
        # Stack of (tag, hard_hidden, zero_font_hidden)
        self._stack: list[tuple[str, bool, bool]] = []

    def _is_suppressed(self) -> bool:
        if not self._stack:
            return False
        if any(hard for _, hard, _ in self._stack):
            return True
        return self._stack[-1][2]

    def _classify_visibility(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        parent_hard: bool,
        parent_zero_font: bool,
    ) -> tuple[bool, bool]:
        if parent_hard or tag in _HTMLTextExtractor._SKIP_TAGS:
            return True, False

        hard_hidden = tag in self._hidden_tags
        zero_font = parent_zero_font
        for name, value in attrs:
            key = (name or "").lower()
            val = (value or "").strip()
            if key == "hidden":
                hard_hidden = True
            elif key == "aria-hidden" and val.lower() == "true":
                hard_hidden = True
            elif key == "class" and val and self._hidden_classes:
                classes = {c.lower() for c in val.split()}
                if classes & self._hidden_classes:
                    hard_hidden = True
            elif key == "id" and val and self._hidden_ids:
                if val.lower() in self._hidden_ids:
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
    hidden_classes, hidden_ids, hidden_tags = _parse_hidden_selectors(raw_html)
    parser = _HTMLTextExtractor(
        hidden_classes=hidden_classes,
        hidden_ids=hidden_ids,
        hidden_tags=hidden_tags,
    )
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


def build_gmail_web_link(
    internet_msg_id: str | None,
    subject: str | None = None,
) -> str | None:
    """Build a direct Gmail web search deep link for an email."""
    clean_id = (internet_msg_id or "").strip()
    if clean_id:
        stripped = clean_id.strip("<>").strip()
        if stripped:
            return f"https://mail.google.com/mail/u/0/#search/{quote(f'rfc822msgid:{stripped}', safe='')}"
    clean_subj = (subject or "").strip()
    if clean_subj and clean_subj != "(no subject)":
        return f"https://mail.google.com/mail/u/0/#search/{quote(clean_subj[:120], safe='')}"
    return None


_NOREPLY_TOKENS = (
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "jobalerts",
    "notifications@",
    "notification@",
    "newsletter@",
    "marketing@",
    "mailer-daemon",
    "news@",
    "digest@",
)


def is_noreply_sender(sender_email: str | None) -> bool:
    """Return True when the sender address looks like an automated/no-reply mailbox."""
    addr = (sender_email or "").strip().lower()
    if not addr:
        return False
    return any(tok in addr for tok in _NOREPLY_TOKENS)


def parse_op_item_title(secret_ref: str | None, fallback: str) -> str:
    """Extract the 1Password item title from `op://<vault>/<item>/<field>`."""
    raw = (secret_ref or "").strip()
    if raw.startswith("op://"):
        parts = raw[5:].split("/")
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    return fallback


def decode_bytes_with_fallback(payload: bytes, charset: str | None = None) -> str:
    """Decode raw email/text bytes cleanly with Windows-1252 fallback for mislabeled ISO-8859-1/ASCII."""
    if not payload:
        return ""
    candidates: list[str] = []
    if charset:
        norm = charset.strip().lower()
        if norm in {"us-ascii", "ascii", "iso-8859-1", "latin-1", "latin1"}:
            # Windows-1252 is a strict superset for smart quotes/dashes commonly mislabeled as latin-1/ascii.
            candidates.extend(["cp1252", "utf-8", norm])
        else:
            candidates.extend([norm, "utf-8", "cp1252"])
    else:
        candidates.extend(["utf-8", "cp1252"])

    seen: set[str] = set()
    for enc in candidates:
        if enc in seen:
            continue
        seen.add(enc)
        try:
            return payload.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def unwrap_format_flowed(text: str, *, delsp: bool = False) -> str:
    """Unwrap RFC 3676 `format=flowed` soft line breaks while preserving quote depth & `-- ` sigs."""
    if not text:
        return ""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    buf: str | None = None
    buf_quote = ""

    def _flush() -> None:
        nonlocal buf
        if buf is not None:
            out.append(buf_quote + buf)
            buf = None

    for line in raw_lines:
        # Count leading '>' quote markers
        q_idx = 0
        while q_idx < len(line) and line[q_idx] == ">":
            q_idx += 1
        quote_prefix = line[:q_idx]
        rest = line[q_idx:]
        # Space-stuffing removal per RFC 3676 section 4.4
        if rest.startswith(" "):
            rest = rest[1:]

        # Signature separator "-- " is NEVER flowed
        is_sig = rest == "-- "
        flowed = (not is_sig) and rest.endswith(" ")
        content = rest[:-1] if (flowed and delsp) else rest

        if buf is None:
            if flowed:
                buf = content
                buf_quote = quote_prefix
            else:
                out.append(quote_prefix + rest)
        else:
            if quote_prefix == buf_quote and not is_sig:
                buf += content
                if not flowed:
                    _flush()
            else:
                _flush()
                if flowed:
                    buf = content
                    buf_quote = quote_prefix
                else:
                    out.append(quote_prefix + rest)
    _flush()
    return "\n".join(out)


def format_quoted_reply(
    body_text: str,
    *,
    original_body: str,
    original_sender: str,
    original_date: str | None = None,
) -> str:
    """Append a standard Mail-style quoted original message beneath a plain-text reply."""
    reply = (body_text or "").rstrip()
    orig = (original_body or "").strip()
    if not orig:
        return reply
    when = (original_date or "").strip() or "earlier"
    who = (original_sender or "").strip() or "sender"
    quoted_lines = [f"> {line}" if line else ">" for line in orig.splitlines()]
    attribution = f"On {when}, {who} wrote:"
    return f"{reply}\n\n{attribution}\n" + "\n".join(quoted_lines)


def encode_imap_ref(uidvalidity: int, uid: str | int, folder: str = "INBOX") -> str:
    """Encode a self-verifying IMAP `message_ref` as `<uidvalidity>:<uid>:<folder>`."""
    return f"{int(uidvalidity)}:{str(uid).strip()}:{folder}"


def decode_imap_ref(message_ref: str) -> tuple[int, str, str]:
    """Decode `<uidvalidity>:<uid>:<folder>` failing closed on malformed refs."""
    raw = (message_ref or "").strip()
    parts = raw.split(":", 2)
    if len(parts) != 3:
        raise MailProviderError("Invalid IMAP message reference format.")
    uv_str, uid_str, folder = parts
    if not uv_str.isdigit() or not uid_str.isdigit() or not folder:
        raise MailProviderError("Invalid IMAP message reference components.")
    return int(uv_str), uid_str, folder


def normalize_msgid(raw: str | None) -> str | None:
    """Normalize an RFC 5322 Message-ID for deduplication and thread grouping."""
    clean = (raw or "").strip()
    if not clean:
        return None
    return clean.strip("<>").strip().lower() or None


def extract_thread_root_id(
    internet_msg_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> str | None:
    """Derive a stable thread root identifier from `References` / `In-Reply-To` / `Message-ID`."""
    if references:
        tokens = re.findall(r"<[^>]+>", references)
        if not tokens:
            tokens = [tok for tok in references.split() if tok.strip()]
        if tokens:
            root = normalize_msgid(tokens[0])
            if root:
                return root
    if in_reply_to:
        root = normalize_msgid(in_reply_to)
        if root:
            return root
    return normalize_msgid(internet_msg_id)
