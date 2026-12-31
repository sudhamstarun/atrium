"""Hardened IMAP4_SSL mail provider (Gmail, iCloud, generic IMAP).

Safety invariants:
- Read operations ALWAYS use `SELECT(..., readonly=True)` and `BODY.PEEK[...]`.
- Never sends email (zero SMTP), never permanently deletes outside reversible filing/draft replace.
- Caps concurrent connections per account via `asyncio.Semaphore(2)`.
- Uses `UID EXPUNGE <uid>` whenever `UIDPLUS` is advertised.
- Error messages never quote untrusted email subjects or filenames.
"""

from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import re
import time
import weakref
from datetime import datetime, timedelta, timezone
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any

from atrium.core.secrets import SecretStore, SecretStoreError
from atrium.modules.mail.providers.base import (
    AttachmentPayload,
    DraftResult,
    DraftTriggerMessage,
    FetchResult,
    FilingAction,
    FilingResult,
    FolderFeedbackMove,
    FolderInfo,
    LiveMessageDetail,
    LiveMessageSummary,
    MailProviderError,
    RawMessage,
    SentContactEntry,
    build_gmail_web_link,
    clean_and_truncate,
    decode_bytes_with_fallback,
    decode_imap_ref,
    detect_bulk_headers,
    encode_imap_ref,
    extract_https_unsubscribe,
    extract_thread_root_id,
    format_quoted_reply,
    make_snippet,
    normalize_msgid,
    parse_sender_identity,
    unwrap_format_flowed,
)

logger = logging.getLogger(__name__)

_UIDVALIDITY_RE = re.compile(rb"UIDVALIDITY\s+(\d+)", re.IGNORECASE)
_COPYUID_RE = re.compile(rb"COPYUID\s+(\d+)\s+\S+\s+(\d+)", re.IGNORECASE)
_FLAGS_RE = re.compile(rb"FLAGS\s*\(([^)]*)\)", re.IGNORECASE)
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.IGNORECASE)
_LIST_MAILBOX_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL|\S+)\s+(?P<name>.+)$')

# Shared per-(event_loop, host, email) IMAP concurrency cap (max 2 simultaneous connections per account).
_ACCOUNT_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Semaphore]] = (
    weakref.WeakKeyDictionary()
)


def _get_account_semaphore(host: str, email_address: str) -> asyncio.Semaphore:
    key = ((host or "").strip().lower(), (email_address or "").strip().lower())
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.Semaphore(2)
    per_loop = _ACCOUNT_SEMAPHORES.get(loop)
    if per_loop is None:
        per_loop = {}
        _ACCOUNT_SEMAPHORES[loop] = per_loop
    sem = per_loop.get(key)
    if sem is None:
        sem = asyncio.Semaphore(2)
        per_loop[key] = sem
    return sem


def _parse_copyuid(copy_data: Any, conn: imaplib.IMAP4_SSL) -> tuple[int, str] | None:
    """Extract `(dest_uidvalidity, dest_uid)` from an RFC 4315 COPYUID response."""
    candidates: list[bytes] = []
    if isinstance(copy_data, (list, tuple)):
        for item in copy_data:
            if isinstance(item, (bytes, bytearray)):
                candidates.append(bytes(item))
            elif isinstance(item, str):
                candidates.append(item.encode("utf-8", errors="ignore"))
    try:
        resp_data = conn.response("COPYUID")
        if resp_data and len(resp_data) == 2 and resp_data[1]:
            for item in resp_data[1]:
                if isinstance(item, (bytes, bytearray)):
                    raw = bytes(item)
                    candidates.append(raw if b"COPYUID" in raw.upper() else b"COPYUID " + raw)
                elif isinstance(item, str):
                    enc = item.encode("utf-8", errors="ignore")
                    candidates.append(enc if b"COPYUID" in enc.upper() else b"COPYUID " + enc)
    except Exception:
        pass
    for raw in candidates:
        m = _COPYUID_RE.search(raw)
        if m:
            return int(m.group(1)), m.group(2).decode("ascii")
    return None


def _decode_hdr(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return value.strip()


def _parse_received_at(date_header: str | None) -> str | None:
    if not date_header:
        return None
    try:
        dt = parsedate_to_datetime(date_header)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return date_header.strip() or None


def _decode_part_text(part: EmailMessage) -> str:
    payload = part.get_payload(decode=True)
    if isinstance(payload, (bytes, bytearray)):
        text = decode_bytes_with_fallback(bytes(payload), part.get_content_charset())
    else:
        try:
            content = part.get_content()
            text = content if isinstance(content, str) else str(content)
        except Exception:
            text = ""
    fmt = (part.get_param("format") or "").strip().lower()
    if fmt == "flowed":
        delsp = (part.get_param("delsp") or "").strip().lower() == "yes"
        text = unwrap_format_flowed(text, delsp=delsp)
    return text


def _extract_body(msg: EmailMessage, max_body_chars: int) -> tuple[str, bool]:
    """Extract preferred plain-text body (concatenating inline parts), falling back to stripped HTML."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ctype = (part.get_content_type() or "").lower()
            if ctype not in {"text/plain", "text/html"}:
                continue
            text = _decode_part_text(part)
            if not text:
                continue
            if ctype == "text/plain":
                plain_parts.append(text)
            else:
                html_parts.append(text)
    else:
        ctype = (msg.get_content_type() or "text/plain").lower()
        text = _decode_part_text(msg)
        if text:
            if ctype == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    raw_text = ""
    is_html = False
    if plain_parts:
        raw_text = "\n\n".join(plain_parts)
    elif html_parts:
        raw_text = "\n\n".join(html_parts)
        is_html = True
    else:
        return "", False

    full_cleaned = clean_and_truncate(raw_text, is_html=is_html, max_chars=0)
    truncated = max_body_chars > 0 and len(full_cleaned) > max_body_chars
    if truncated:
        return full_cleaned[: max(0, max_body_chars - 1)].rstrip() + "…", True
    return full_cleaned, False


def _parse_uidvalidity(conn: imaplib.IMAP4_SSL) -> int | None:
    try:
        resp_data = conn.response("UIDVALIDITY")
    except Exception:
        return None
    if resp_data and len(resp_data) == 2 and resp_data[1]:
        first = resp_data[1][0]
        if isinstance(first, bytes):
            raw = first.strip()
            if raw.isdigit():
                return int(raw)
            match = _UIDVALIDITY_RE.search(raw)
            if match:
                return int(match.group(1))
        elif isinstance(first, str) and first.strip().isdigit():
            return int(first.strip())
    return None


def _has_uidplus(conn: imaplib.IMAP4_SSL) -> bool:
    caps = getattr(conn, "capabilities", None) or ()
    return any(str(c).upper() == "UIDPLUS" for c in caps)


def _expunge_uids(conn: imaplib.IMAP4_SSL, uids: list[str]) -> None:
    """Use `UID EXPUNGE <uid>` when `UIDPLUS` is advertised so unrelated `\\Deleted` mail is untouched."""
    clean_uids = [u for u in uids if str(u).isdigit()]
    if not clean_uids:
        return
    if _has_uidplus(conn):
        for uid in clean_uids:
            conn.uid("EXPUNGE", uid)
    else:
        conn.expunge()


def _quote_mailbox(name: str) -> str:
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _extract_raw_rfc822(fetch_data: Any) -> bytes | None:
    if not fetch_data:
        return None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _extract_fetch_flags(fetch_data: Any) -> set[str]:
    if not fetch_data:
        return set()
    for item in fetch_data:
        meta = item[0] if isinstance(item, tuple) else item
        if isinstance(meta, (bytes, bytearray)):
            match = _FLAGS_RE.search(bytes(meta))
            if match:
                return {tok.decode("utf-8", errors="ignore").lower() for tok in match.group(1).split()}
    return set()


def _extract_internaldate(fetch_data: Any) -> datetime | None:
    if not fetch_data:
        return None
    for item in fetch_data:
        meta = item[0] if isinstance(item, tuple) else item
        if isinstance(meta, (bytes, bytearray)):
            match = _INTERNALDATE_RE.search(bytes(meta))
            if match:
                raw_date = match.group(1).decode("utf-8", errors="ignore")
                try:
                    dt = parsedate_to_datetime(raw_date)
                    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
                except Exception:
                    try:
                        dt = datetime.strptime(raw_date, "%d-%b-%Y %H:%M:%S %z")
                        return dt.astimezone(timezone.utc)
                    except Exception:
                        return None
    return None


def _iter_attachment_parts(msg: EmailMessage) -> list[tuple[int, EmailMessage]]:
    parts: list[tuple[int, EmailMessage]] = []
    if not msg.is_multipart():
        return parts
    idx = 0
    for part in msg.walk():
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        if disp != "attachment" and not filename:
            continue
        parts.append((idx, part))
        idx += 1
    return parts


def _extract_attachments(msg: EmailMessage) -> list[dict[str, Any]]:
    """Extract indexed attachment metadata without storing binary payloads."""
    attachments: list[dict[str, Any]] = []
    for idx, part in _iter_attachment_parts(msg):
        filename = part.get_filename()
        decoded_name = _decode_hdr(filename) if filename else "attachment"
        payload = part.get_payload(decode=True)
        size_bytes = len(payload) if isinstance(payload, (bytes, bytearray)) else None
        attachments.append(
            {
                "index": idx,
                "filename": decoded_name,
                "content_type": (part.get_content_type() or "application/octet-stream").lower(),
                "size_bytes": size_bytes,
            }
        )
    return attachments


def _parse_list_line(raw: Any) -> tuple[set[str], str] | None:
    text = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    match = _LIST_MAILBOX_RE.match(text.strip())
    if not match:
        return None
    flags = {tok.lower() for tok in match.group("flags").split()}
    name = match.group("name").strip()
    if name.startswith('"') and name.endswith('"') and len(name) >= 2:
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if not name:
        return None
    return flags, name


def _classify_folder_role(name: str, flags: set[str], label_prefix: str = "Atrium") -> str:
    low = name.lower()
    if "\\noselect" in flags:
        return "custom"
    if low == "inbox":
        return "inbox"
    if "\\sent" in flags or low in {"sent", "sent messages", "sent items", "[gmail]/sent mail"}:
        return "sent"
    if "\\drafts" in flags or low in {"drafts", "[gmail]/drafts"}:
        return "drafts"
    if "\\trash" in flags or low in {"trash", "deleted messages", "deleted items", "[gmail]/trash"}:
        return "trash"
    if "\\junk" in flags or low in {"junk", "spam", "[gmail]/spam"}:
        return "junk"
    if "\\archive" in flags or "\\all" in flags or low in {"archive", "[gmail]/all mail"}:
        return "archive"
    prefix_low = (label_prefix or "Atrium").strip().lower()
    if low == prefix_low or low.startswith(f"{prefix_low}/"):
        return "atrium"
    return "custom"


def _detect_special_folders(conn: imaplib.IMAP4_SSL, host: str) -> dict[str, str]:
    """Detect special-use mailboxes via RFC 6154 LIST attributes with Gmail/iCloud fallbacks."""
    is_gmail = "gmail" in (host or "").lower()
    detected: dict[str, str] = {
        "drafts": "[Gmail]/Drafts" if is_gmail else "Drafts",
        "sent": "[Gmail]/Sent Mail" if is_gmail else "Sent",
        "trash": "[Gmail]/Trash" if is_gmail else "Trash",
        "junk": "[Gmail]/Spam" if is_gmail else "Junk",
        "archive": "[Gmail]/All Mail" if is_gmail else "Archive",
    }
    try:
        status, lines = conn.list()
        if status == "OK" and lines:
            for raw in lines:
                parsed = _parse_list_line(raw)
                if parsed is None:
                    continue
                flags, name = parsed
                if "\\drafts" in flags:
                    detected["drafts"] = name
                elif "\\sent" in flags:
                    detected["sent"] = name
                elif "\\trash" in flags:
                    detected["trash"] = name
                elif "\\junk" in flags:
                    detected["junk"] = name
                elif "\\archive" in flags:
                    detected["archive"] = name
    except Exception:
        pass
    return detected


def _detect_drafts_folder(conn: imaplib.IMAP4_SSL, host: str) -> str:
    return _detect_special_folders(conn, host)["drafts"]


def _imap_escape_search(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _parse_status_counts(status_resp: Any) -> tuple[int, int]:
    """Parse `(MESSAGES n UNSEEN m)` from an IMAP STATUS response."""
    total = 0
    unread = 0
    if not status_resp:
        return total, unread
    joined = b" ".join(x if isinstance(x, (bytes, bytearray)) else str(x).encode("utf-8", "ignore") for x in status_resp)
    m_msg = re.search(rb"MESSAGES\s+(\d+)", joined, re.IGNORECASE)
    m_unseen = re.search(rb"UNSEEN\s+(\d+)", joined, re.IGNORECASE)
    if m_msg:
        total = int(m_msg.group(1))
    if m_unseen:
        unread = int(m_unseen.group(1))
    return total, unread


def _build_search_criteria(
    *,
    query: str | None = None,
    from_addr: str | None = None,
    to_addr: str | None = None,
    subject: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unread: bool | None = None,
    flagged: bool | None = None,
) -> str:
    parts: list[str] = []
    if from_addr and from_addr.strip():
        parts.append(f"FROM {_imap_escape_search(from_addr.strip())}")
    if to_addr and to_addr.strip():
        parts.append(f"TO {_imap_escape_search(to_addr.strip())}")
    if subject and subject.strip():
        parts.append(f"SUBJECT {_imap_escape_search(subject.strip())}")
    if query and query.strip():
        parts.append(f"TEXT {_imap_escape_search(query.strip())}")
    if since and since.strip():
        dt = _parse_date_arg(since)
        if dt is not None:
            parts.append(f"SINCE {dt.strftime('%d-%b-%Y')}")
    if before and before.strip():
        dt = _parse_date_arg(before)
        if dt is not None:
            parts.append(f"BEFORE {dt.strftime('%d-%b-%Y')}")
    if unread is True:
        parts.append("UNSEEN")
    elif unread is False:
        parts.append("SEEN")
    if flagged is True:
        parts.append("FLAGGED")
    elif flagged is False:
        parts.append("UNFLAGGED")
    return " ".join(parts) if parts else "ALL"


def _parse_date_arg(raw: str) -> datetime | None:
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        try:
            dt = datetime.strptime(s, "%Y-%m-%d")
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _parse_raw_message_obj(
    *,
    raw_bytes: bytes,
    uid: int | str,
    uidvalidity: int | None,
    max_body_chars: int,
    is_gmail: bool,
) -> tuple[RawMessage, bool]:
    parsed = email.message_from_bytes(raw_bytes, policy=policy.default)
    assert isinstance(parsed, EmailMessage)
    body_text, body_truncated = _extract_body(parsed, max_body_chars)
    subject = _decode_hdr(parsed.get("Subject")) or "(no subject)"
    sender = _decode_hdr(parsed.get("From")) or "(unknown sender)"
    sender_email, sender_domain = parse_sender_identity(sender)
    raw_reply_to = _decode_hdr(parsed.get("Reply-To")) or None
    reply_to_email, _ = parse_sender_identity(raw_reply_to)
    reply_to = reply_to_email or raw_reply_to
    to_addresses = _decode_hdr(parsed.get("To")) or None
    cc_addresses = _decode_hdr(parsed.get("Cc")) or None
    attachments = _extract_attachments(parsed)
    list_unsub = parsed.get("List-Unsubscribe")
    precedence = parsed.get("Precedence")
    auto_submitted = parsed.get("Auto-Submitted")
    is_bulk = detect_bulk_headers(
        list_unsubscribe=list_unsub,
        precedence=precedence,
        auto_submitted=auto_submitted,
    )
    unsubscribe_url = extract_https_unsubscribe(list_unsub)
    received_at = _parse_received_at(parsed.get("Date"))
    internet_msg_id = (parsed.get("Message-ID") or "").strip() or None
    in_reply_to = (parsed.get("In-Reply-To") or "").strip() or None
    references = (parsed.get("References") or "").strip() or None
    thread_root_id = extract_thread_root_id(internet_msg_id, in_reply_to, references)
    web_link = build_gmail_web_link(internet_msg_id, subject) if is_gmail else None
    msg = RawMessage(
        external_id=str(uid),
        internet_msg_id=internet_msg_id,
        in_reply_to=in_reply_to,
        references=references,
        thread_root_id=thread_root_id,
        sender=sender,
        sender_email=sender_email,
        sender_domain=sender_domain,
        reply_to=reply_to,
        to_addresses=to_addresses,
        cc_addresses=cc_addresses,
        web_link=web_link,
        has_attachments=bool(attachments),
        attachments=attachments,
        is_bulk=is_bulk,
        unsubscribe_url=unsubscribe_url,
        subject=subject,
        body_text=body_text,
        received_at=received_at,
        snippet=make_snippet(body_text),
        uidvalidity=uidvalidity,
    )
    return msg, body_truncated


class ImapMailProvider:
    """Hardened IMAP4_SSL provider (defaults to Gmail `imap.gmail.com:993`)."""

    def __init__(
        self,
        *,
        email_address: str,
        secret_ref: str,
        secret_store: SecretStore,
        host: str = "imap.gmail.com",
        port: int = 993,
        folder: str = "INBOX",
        drafts_folder: str | None = None,
        label_prefix: str = "Atrium",
    ) -> None:
        self.email_address = email_address
        self.secret_ref = secret_ref
        self.secret_store = secret_store
        self.host = host
        self.port = port
        self.folder = folder
        self.drafts_folder = drafts_folder
        self.label_prefix = label_prefix
        self._fallback_sem = asyncio.Semaphore(2)

    @property
    def _sem(self) -> asyncio.Semaphore:
        try:
            asyncio.get_running_loop()
            return _get_account_semaphore(self.host, self.email_address)
        except RuntimeError:
            return self._fallback_sem

    async def _load_password(self) -> str:
        try:
            password = await self.secret_store.get(self.secret_ref)
        except SecretStoreError as exc:
            raise MailProviderError(f"Failed to read IMAP credential from {self.secret_ref!r}: {exc}") from exc
        if not password:
            raise MailProviderError(f"Missing IMAP password at secret reference {self.secret_ref!r}.")
        return password

    async def _run_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        async with self._sem:
            return await asyncio.to_thread(fn, *args, **kwargs)

    def _connect_and_login(self, password: str) -> imaplib.IMAP4_SSL:
        conn = imaplib.IMAP4_SSL(self.host, self.port)
        conn.login(self.email_address, password)
        return conn

    async def fetch_messages(
        self,
        *,
        cursor: dict[str, Any],
        lookback_days: int,
        max_messages: int,
        max_body_chars: int,
    ) -> FetchResult:
        password = await self._load_password()
        return await self._run_sync(
            self._fetch_sync,
            password=password,
            cursor=cursor,
            lookback_days=lookback_days,
            max_messages=max_messages,
            max_body_chars=max_body_chars,
        )

    def _fetch_sync(
        self,
        *,
        password: str,
        cursor: dict[str, Any],
        lookback_days: int,
        max_messages: int,
        max_body_chars: int,
    ) -> FetchResult:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)

            # HARD GUARDRAIL: always open IMAP folders strictly read-only.
            status, _ = conn.select(self.folder, readonly=True)
            if status != "OK":
                raise MailProviderError(f"IMAP SELECT({self.folder!r}, readonly=True) failed: {status}")

            uidvalidity = _parse_uidvalidity(conn)
            prev_uidvalidity = cursor.get("uidvalidity")
            prev_last_uid = int(cursor.get("last_uid") or 0)

            if uidvalidity is not None and prev_uidvalidity is not None and int(prev_uidvalidity) != uidvalidity:
                prev_last_uid = 0

            if prev_last_uid > 0:
                search_criteria = f"UID {prev_last_uid + 1}:*"
            else:
                since_dt = datetime.now(timezone.utc) - timedelta(days=lookback_days)
                search_criteria = f"SINCE {since_dt.strftime('%d-%b-%Y')}"

            status, data = conn.uid("SEARCH", None, search_criteria)
            if status != "OK":
                raise MailProviderError(f"IMAP UID SEARCH failed ({search_criteria}): {status}")

            raw_uids = data[0].split() if data and data[0] else []
            uids = sorted(int(u) for u in raw_uids if u.isdigit() and int(u) > prev_last_uid)
            if max_messages > 0 and len(uids) > max_messages:
                uids = uids[-max_messages:] if prev_last_uid == 0 else uids[:max_messages]

            messages: list[RawMessage] = []
            highest_uid = prev_last_uid
            is_gmail = "gmail" in (self.host or "").lower()
            for uid in uids:
                f_status, f_data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if f_status != "OK":
                    logger.warning("IMAP UID FETCH %d failed with status %s", uid, f_status)
                    continue
                raw_bytes = _extract_raw_rfc822(f_data)
                if not raw_bytes:
                    continue
                msg, _truncated = _parse_raw_message_obj(
                    raw_bytes=raw_bytes,
                    uid=uid,
                    uidvalidity=uidvalidity,
                    max_body_chars=max_body_chars,
                    is_gmail=is_gmail,
                )
                messages.append(msg)
                if uid > highest_uid:
                    highest_uid = uid

            new_cursor: dict[str, Any] = {
                "folder": self.folder,
                "uidvalidity": uidvalidity,
                "last_uid": highest_uid,
            }
            return FetchResult(messages=messages, cursor=new_cursor)
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    # --- Layer 1: Live Read Primitives ---

    async def list_folders(self) -> list[FolderInfo]:
        password = await self._load_password()
        return await self._run_sync(self._list_folders_sync, password=password)

    def _list_folders_sync(self, *, password: str) -> list[FolderInfo]:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            status, lines = conn.list()
            if status != "OK":
                raise MailProviderError(f"IMAP LIST failed: {status}")
            folders: list[FolderInfo] = []
            for raw in lines or []:
                parsed = _parse_list_line(raw)
                if parsed is None:
                    continue
                flags, name = parsed
                if "\\noselect" in flags:
                    continue
                total, unread = 0, 0
                try:
                    st_status, st_data = conn.status(_quote_mailbox(name), "(MESSAGES UNSEEN)")
                    if st_status == "OK":
                        total, unread = _parse_status_counts(st_data)
                except Exception:
                    pass
                folders.append(
                    FolderInfo(
                        name=name,
                        role=_classify_folder_role(name, flags, self.label_prefix),
                        total_count=total,
                        unread_count=unread,
                    )
                )
            return folders
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP list_folders error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def find_messages(
        self,
        *,
        folder: str | None = None,
        query: str | None = None,
        from_addr: str | None = None,
        to_addr: str | None = None,
        subject: str | None = None,
        since: str | None = None,
        before: str | None = None,
        unread: bool | None = None,
        flagged: bool | None = None,
        limit: int = 25,
    ) -> list[LiveMessageSummary]:
        password = await self._load_password()
        return await self._run_sync(
            self._find_messages_sync,
            password=password,
            folder=folder,
            query=query,
            from_addr=from_addr,
            to_addr=to_addr,
            subject=subject,
            since=since,
            before=before,
            unread=unread,
            flagged=flagged,
            limit=max(1, min(int(limit), 100)),
        )

    def _find_messages_sync(
        self,
        *,
        password: str,
        folder: str | None,
        query: str | None,
        from_addr: str | None,
        to_addr: str | None,
        subject: str | None,
        since: str | None,
        before: str | None,
        unread: bool | None,
        flagged: bool | None,
        limit: int,
    ) -> list[LiveMessageSummary]:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            target_folders: list[str]
            if folder and folder.strip():
                target_folders = [folder.strip()]
            else:
                target_folders = []
                l_status, l_lines = conn.list()
                if l_status == "OK" and l_lines:
                    for raw in l_lines:
                        parsed = _parse_list_line(raw)
                        if parsed is None:
                            continue
                        flags, name = parsed
                        role = _classify_folder_role(name, flags, self.label_prefix)
                        if "\\noselect" in flags or role in {"trash", "junk"}:
                            continue
                        target_folders.append(name)
                if not target_folders:
                    target_folders = [self.folder]

            criteria = _build_search_criteria(
                query=query,
                from_addr=from_addr,
                to_addr=to_addr,
                subject=subject,
                since=since,
                before=before,
                unread=unread,
                flagged=flagged,
            )

            collected: list[tuple[float, LiveMessageSummary]] = []
            seen_msgids: set[str] = set()

            for fname in target_folders:
                sel_status, _ = conn.select(_quote_mailbox(fname), readonly=True)
                if sel_status != "OK":
                    continue
                uv = _parse_uidvalidity(conn) or 0
                s_status, s_data = conn.uid("SEARCH", None, criteria)
                if s_status != "OK" or not s_data or not s_data[0]:
                    continue
                uids = sorted(
                    (int(u) for u in s_data[0].split() if u.isdigit()),
                    reverse=True,
                )[:limit]
                for uid in uids:
                    f_status, f_data = conn.uid(
                        "FETCH",
                        str(uid),
                        "(FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES)])",
                    )
                    if f_status != "OK":
                        continue
                    hdr_bytes = _extract_raw_rfc822(f_data)
                    if not hdr_bytes:
                        continue
                    parsed_hdr = email.message_from_bytes(hdr_bytes, policy=policy.default)
                    imsg = (parsed_hdr.get("Message-ID") or "").strip() or None
                    norm_id = normalize_msgid(imsg)
                    # Deduplicate Gmail multi-folder hits unless the user asked for a specific folder.
                    if not folder and norm_id and norm_id in seen_msgids:
                        continue
                    if norm_id:
                        seen_msgids.add(norm_id)

                    flags = _extract_fetch_flags(f_data)
                    internal_dt = _extract_internaldate(f_data)
                    received_iso = (
                        internal_dt.isoformat()
                        if internal_dt is not None
                        else _parse_received_at(parsed_hdr.get("Date"))
                    )
                    sort_ts = internal_dt.timestamp() if internal_dt is not None else float(uid)
                    in_reply_to = (parsed_hdr.get("In-Reply-To") or "").strip() or None
                    references = (parsed_hdr.get("References") or "").strip() or None
                    thread_root = extract_thread_root_id(imsg, in_reply_to, references)

                    collected.append(
                        (
                            sort_ts,
                            LiveMessageSummary(
                                message_ref=encode_imap_ref(uv, uid, fname),
                                folder=fname,
                                sender=_decode_hdr(parsed_hdr.get("From")) or "(unknown sender)",
                                to_addresses=_decode_hdr(parsed_hdr.get("To")) or None,
                                subject=_decode_hdr(parsed_hdr.get("Subject")) or "(no subject)",
                                received_at=received_iso,
                                snippet="",
                                unread="\\seen" not in flags,
                                flagged="\\flagged" in flags,
                                has_attachments=False,
                                categories=[fname] if fname.startswith(f"{self.label_prefix}/") else [],
                                internet_msg_id=imsg,
                                thread_root_id=thread_root,
                            ),
                        )
                    )

            collected.sort(key=lambda pair: pair[0], reverse=True)
            return [summary for _, summary in collected[:limit]]
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP find_messages error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def fetch_message(
        self,
        *,
        message_ref: str,
        max_body_chars: int = 8000,
    ) -> LiveMessageDetail:
        password = await self._load_password()
        return await self._run_sync(
            self._fetch_message_sync,
            password=password,
            message_ref=message_ref,
            max_body_chars=max_body_chars,
        )

    def _fetch_message_sync(
        self,
        *,
        password: str,
        message_ref: str,
        max_body_chars: int,
    ) -> LiveMessageDetail:
        expected_uv, uid, folder = decode_imap_ref(message_ref)
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sel_status, _ = conn.select(_quote_mailbox(folder), readonly=True)
            if sel_status != "OK":
                raise MailProviderError(f"IMAP SELECT({folder!r}, readonly=True) failed: {sel_status}")
            current_uv = _parse_uidvalidity(conn)
            if current_uv != expected_uv:
                raise MailProviderError(
                    f"IMAP UIDVALIDITY mismatch for {folder!r}: expected {expected_uv}, got {current_uv}."
                )
            f_status, f_data = conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[])")
            if f_status != "OK":
                raise MailProviderError("IMAP message fetch failed.")
            raw_bytes = _extract_raw_rfc822(f_data)
            if not raw_bytes:
                raise MailProviderError("IMAP message was not found.")
            flags = _extract_fetch_flags(f_data)
            msg, truncated = _parse_raw_message_obj(
                raw_bytes=raw_bytes,
                uid=uid,
                uidvalidity=current_uv,
                max_body_chars=max_body_chars,
                is_gmail="gmail" in (self.host or "").lower(),
            )
            return LiveMessageDetail(
                message_ref=encode_imap_ref(current_uv, uid, folder),
                folder=folder,
                sender=msg.sender,
                sender_email=msg.sender_email,
                reply_to=msg.reply_to,
                to_addresses=msg.to_addresses,
                cc_addresses=msg.cc_addresses,
                subject=msg.subject,
                body_text=msg.body_text,
                received_at=msg.received_at,
                internet_msg_id=msg.internet_msg_id,
                in_reply_to=msg.in_reply_to,
                references=msg.references,
                thread_root_id=msg.thread_root_id,
                unread="\\seen" not in flags,
                flagged="\\flagged" in flags,
                has_attachments=msg.has_attachments,
                attachments=msg.attachments,
                categories=[folder] if folder.startswith(f"{self.label_prefix}/") else [],
                web_link=msg.web_link,
                is_bulk=msg.is_bulk,
                body_truncated=truncated,
            )
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP fetch_message error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def fetch_attachment(
        self,
        *,
        message_ref: str,
        index: int,
    ) -> AttachmentPayload:
        password = await self._load_password()
        return await self._run_sync(
            self._fetch_attachment_sync,
            password=password,
            message_ref=message_ref,
            index=index,
        )

    def _fetch_attachment_sync(
        self,
        *,
        password: str,
        message_ref: str,
        index: int,
    ) -> AttachmentPayload:
        expected_uv, uid, folder = decode_imap_ref(message_ref)
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sel_status, _ = conn.select(_quote_mailbox(folder), readonly=True)
            if sel_status != "OK":
                raise MailProviderError("IMAP folder could not be opened read-only.")
            current_uv = _parse_uidvalidity(conn)
            if current_uv != expected_uv:
                raise MailProviderError("IMAP UIDVALIDITY mismatch; refusing attachment read.")
            f_status, f_data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if f_status != "OK":
                raise MailProviderError("IMAP message fetch failed.")
            raw_bytes = _extract_raw_rfc822(f_data)
            if not raw_bytes:
                raise MailProviderError("IMAP message was not found.")
            parsed = email.message_from_bytes(raw_bytes, policy=policy.default)
            assert isinstance(parsed, EmailMessage)
            parts = _iter_attachment_parts(parsed)
            if index < 0 or index >= len(parts):
                raise MailProviderError(f"Attachment index {index} out of range.")
            _, part = parts[index]
            payload = part.get_payload(decode=True) or b""
            filename = _decode_hdr(part.get_filename()) if part.get_filename() else "attachment"
            return AttachmentPayload(
                index=index,
                filename=filename,
                content_type=(part.get_content_type() or "application/octet-stream").lower(),
                data=bytes(payload),
            )
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP attachment error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    # --- Layer 1: Safe Write Primitives (Strictly Reversible, Never Send/Permanent Delete) ---

    async def apply_labels(
        self,
        *,
        message_ref: str,
        add_labels: list[str] | None = None,
        remove_labels: list[str] | None = None,
        flag: bool | None = None,
        mark_read: bool | None = None,
    ) -> dict[str, Any]:
        password = await self._load_password()
        return await self._run_sync(
            self._apply_labels_sync,
            password=password,
            message_ref=message_ref,
            add_labels=list(add_labels or []),
            remove_labels=list(remove_labels or []),
            flag=flag,
            mark_read=mark_read,
        )

    def _apply_labels_sync(
        self,
        *,
        password: str,
        message_ref: str,
        add_labels: list[str],
        remove_labels: list[str],
        flag: bool | None,
        mark_read: bool | None,
    ) -> dict[str, Any]:
        expected_uv, uid, folder = decode_imap_ref(message_ref)
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sel_status, _ = conn.select(_quote_mailbox(folder), readonly=False)
            if sel_status != "OK":
                raise MailProviderError(f"IMAP SELECT({folder!r}, readonly=False) failed: {sel_status}")
            current_uv = _parse_uidvalidity(conn)
            if current_uv != expected_uv:
                raise MailProviderError(
                    f"IMAP UIDVALIDITY mismatch for {folder!r}: expected {expected_uv}, got {current_uv}."
                )

            if mark_read is True:
                conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            elif mark_read is False:
                conn.uid("STORE", uid, "-FLAGS", "(\\Seen)")

            if flag is True:
                conn.uid("STORE", uid, "+FLAGS", "(\\Flagged)")
            elif flag is False:
                conn.uid("STORE", uid, "-FLAGS", "(\\Flagged)")

            for label in add_labels:
                clean = label.strip()
                if not clean:
                    continue
                quoted = _quote_mailbox(clean)
                conn.create(quoted)
                c_status, c_data = conn.uid("COPY", uid, quoted)
                if c_status != "OK":
                    raise MailProviderError(f"IMAP UID COPY to {clean!r} failed: {c_status} {c_data}")

            # Removing a label on IMAP means removing its copy from that label mailbox (never Trash/All Mail).
            for label in remove_labels:
                clean = label.strip()
                if not clean or clean.lower() == folder.lower():
                    continue
                if clean.lower() in {"inbox", "[gmail]/all mail", "[gmail]/trash", "trash"}:
                    continue
                self._remove_from_folder_by_msgid_sync(conn, source_folder=folder, uid=uid, target_folder=clean)

            return {
                "message_ref": encode_imap_ref(current_uv, uid, folder),
                "folder": folder,
                "added_labels": add_labels,
                "removed_labels": remove_labels,
                "flag": flag,
                "mark_read": mark_read,
            }
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP apply_labels error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    def _remove_from_folder_by_msgid_sync(
        self,
        conn: imaplib.IMAP4_SSL,
        *,
        source_folder: str,
        uid: str,
        target_folder: str,
    ) -> None:
        """Safely remove a message's stale label copy from `target_folder` using Message-ID."""
        f_status, f_data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        if f_status != "OK":
            return
        hdr_bytes = _extract_raw_rfc822(f_data)
        if not hdr_bytes:
            return
        imsg = (email.message_from_bytes(hdr_bytes, policy=policy.default).get("Message-ID") or "").strip()
        if not imsg:
            return
        try:
            st, _ = conn.select(_quote_mailbox(target_folder), readonly=False)
            if st == "OK":
                s_status, s_data = conn.uid("SEARCH", None, f"HEADER Message-ID {_imap_escape_search(imsg)}")
                if s_status == "OK" and s_data and s_data[0]:
                    rm_uids = [u.decode("ascii") for u in s_data[0].split() if u.isdigit()]
                    for ruid in rm_uids:
                        conn.uid("STORE", ruid, "+FLAGS", "(\\Deleted)")
                    _expunge_uids(conn, rm_uids)
        except Exception as exc:
            logger.debug("Could not remove stale label copy from %s: %s", target_folder, exc)
        finally:
            conn.select(_quote_mailbox(source_folder), readonly=False)

    async def file_message(
        self,
        *,
        message_ref: str,
        destination_folder: str,
        mark_read: bool | None = None,
    ) -> dict[str, Any]:
        password = await self._load_password()
        return await self._run_sync(
            self._file_message_sync,
            password=password,
            message_ref=message_ref,
            destination_folder=destination_folder,
            mark_read=mark_read,
        )

    def _file_message_sync(
        self,
        *,
        password: str,
        message_ref: str,
        destination_folder: str,
        mark_read: bool | None,
    ) -> dict[str, Any]:
        expected_uv, uid, folder = decode_imap_ref(message_ref)
        dest = (destination_folder or "").strip()
        if not dest:
            raise MailProviderError("destination_folder is required.")
        if dest.lower() == "archive" and "gmail" in self.host.lower():
            dest = "[Gmail]/All Mail"
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sel_status, _ = conn.select(_quote_mailbox(folder), readonly=False)
            if sel_status != "OK":
                raise MailProviderError(f"IMAP SELECT({folder!r}, readonly=False) failed: {sel_status}")
            current_uv = _parse_uidvalidity(conn)
            if current_uv != expected_uv:
                raise MailProviderError(
                    f"IMAP UIDVALIDITY mismatch for {folder!r}: expected {expected_uv}, got {current_uv}."
                )

            if mark_read is True:
                conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            elif mark_read is False:
                conn.uid("STORE", uid, "-FLAGS", "(\\Seen)")

            quoted_dest = _quote_mailbox(dest)
            dest_uv: int | None = current_uv
            dest_uid: str = uid
            if dest.lower() != folder.lower():
                # Capture Message-ID before moving as fallback if server omits COPYUID.
                orig_imsg: str | None = None
                try:
                    mh_st, mh_data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                    if mh_st == "OK":
                        raw_mh = _extract_raw_rfc822(mh_data)
                        if raw_mh:
                            orig_imsg = (
                                email.message_from_bytes(raw_mh, policy=policy.default).get("Message-ID") or ""
                            ).strip() or None
                except Exception:
                    orig_imsg = None

                conn.create(quoted_dest)
                copy_status, copy_data = conn.uid("COPY", uid, quoted_dest)
                if copy_status != "OK":
                    raise MailProviderError(f"IMAP UID COPY to {dest!r} failed: {copy_status} {copy_data}")
                parsed_copyuid = _parse_copyuid(copy_data, conn)

                del_status, del_data = conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
                if del_status != "OK":
                    raise MailProviderError(f"IMAP UID STORE \\Deleted failed: {del_status} {del_data}")
                _expunge_uids(conn, [uid])

                if parsed_copyuid is not None:
                    dest_uv, dest_uid = parsed_copyuid
                elif orig_imsg:
                    try:
                        ds_st, _ = conn.select(quoted_dest, readonly=True)
                        if ds_st == "OK":
                            real_dest_uv = _parse_uidvalidity(conn)
                            s_st, s_data = conn.uid(
                                "SEARCH", None, f"HEADER Message-ID {_imap_escape_search(orig_imsg)}"
                            )
                            if real_dest_uv is not None and s_st == "OK" and s_data and s_data[0]:
                                found_uids = sorted(
                                    (int(u) for u in s_data[0].split() if u.isdigit()),
                                    reverse=True,
                                )
                                if found_uids:
                                    dest_uv = real_dest_uv
                                    dest_uid = str(found_uids[0])
                    except Exception as exc:
                        logger.debug("Fallback destination UID lookup failed for %s: %s", dest, exc)

            new_ref = encode_imap_ref(dest_uv or 0, dest_uid, dest)
            return {
                "message_ref": new_ref,
                "previous_folder": folder,
                "destination_folder": dest,
                "mark_read": mark_read,
            }
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP file_message error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def apply_filing(
        self,
        *,
        external_id: str,
        action: FilingAction,
        expected_uidvalidity: int | None = None,
        folder_ids: dict[str, str] | None = None,
    ) -> FilingResult:
        del folder_ids  # Unused for IMAP
        password = await self._load_password()
        return await self._run_sync(
            self._apply_filing_sync,
            password=password,
            uid=str(external_id),
            action=action,
            expected_uidvalidity=expected_uidvalidity,
        )

    def _apply_filing_sync(
        self,
        *,
        password: str,
        uid: str,
        action: FilingAction,
        expected_uidvalidity: int | None,
    ) -> FilingResult:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            status, _ = conn.select(self.folder, readonly=False)
            if status != "OK":
                raise MailProviderError(f"IMAP SELECT({self.folder!r}, readonly=False) failed: {status}")

            current_uidvalidity = _parse_uidvalidity(conn)
            if expected_uidvalidity is None:
                raise MailProviderError(
                    f"Missing expected UIDVALIDITY for {self.folder!r} UID {uid}. Aborting filing."
                )
            if current_uidvalidity != expected_uidvalidity:
                raise MailProviderError(
                    f"IMAP UIDVALIDITY mismatch for {self.folder!r}: "
                    f"expected {expected_uidvalidity}, got {current_uidvalidity}. Aborting filing."
                )

            target_label = action.label
            if target_label.lower() == "archive" and "gmail" in (self.host or "").lower():
                target_label = "[Gmail]/All Mail"
            is_same_inbox = target_label.lower() == self.folder.lower()
            quoted_label = _quote_mailbox(target_label)
            if not is_same_inbox and target_label != "[Gmail]/All Mail":
                conn.create(quoted_label)

            if action.mark_read:
                seen_status, seen_data = conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                if seen_status != "OK":
                    raise MailProviderError(
                        f"IMAP UID STORE \\Seen on {uid} failed: {seen_status} {seen_data}"
                    )

            if action.flag_important:
                flag_status, flag_data = conn.uid("STORE", uid, "+FLAGS", "(\\Flagged)")
                if flag_status != "OK":
                    logger.warning("IMAP UID STORE \\Flagged on %s failed: %s %s", uid, flag_status, flag_data)

            if not is_same_inbox:
                copy_status, copy_data = conn.uid("COPY", uid, quoted_label)
                if copy_status != "OK":
                    raise MailProviderError(
                        f"IMAP UID COPY {uid} -> {target_label!r} failed: {copy_status} {copy_data}"
                    )

            if action.previous_label and action.previous_label != action.label and action.previous_label.lower() != self.folder.lower():
                self._remove_from_folder_by_msgid_sync(
                    conn,
                    source_folder=self.folder,
                    uid=uid,
                    target_folder=action.previous_label,
                )

            if action.archive_from_inbox:
                del_status, del_data = conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
                if del_status != "OK":
                    raise MailProviderError(
                        f"IMAP UID STORE \\Deleted on {uid} failed: {del_status} {del_data}"
                    )
                _expunge_uids(conn, [uid])

            return FilingResult(status=action.next_status)
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP filing error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def apply_filing_batch(
        self,
        *,
        entries: list[dict[str, Any]],
    ) -> dict[str, FilingResult | Exception]:
        """Apply filing actions for multiple UIDs over a single IMAP TLS session."""
        if not entries:
            return {}
        password = await self._load_password()
        return await self._run_sync(
            self._apply_filing_batch_sync,
            password=password,
            entries=entries,
        )

    def _apply_filing_batch_sync(
        self,
        *,
        password: str,
        entries: list[dict[str, Any]],
    ) -> dict[str, FilingResult | Exception]:
        outcomes: dict[str, FilingResult | Exception] = {}
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            status, _ = conn.select(self.folder, readonly=False)
            if status != "OK":
                err = MailProviderError(f"IMAP SELECT({self.folder!r}, readonly=False) failed: {status}")
                return {str(e["item_id"]): err for e in entries}

            current_uidvalidity = _parse_uidvalidity(conn)
            created_labels: set[str] = set()
            expunge_uids: list[str] = []

            for entry in entries:
                item_id = str(entry["item_id"])
                uid = str(entry["external_id"])
                action: FilingAction = entry["action"]
                expected_uidvalidity = entry.get("expected_uidvalidity")
                try:
                    if expected_uidvalidity is None:
                        raise MailProviderError(
                            f"Missing expected UIDVALIDITY for {self.folder!r} UID {uid}. Aborting filing."
                        )
                    if current_uidvalidity != expected_uidvalidity:
                        raise MailProviderError(
                            f"IMAP UIDVALIDITY mismatch for {self.folder!r}: "
                            f"expected {expected_uidvalidity}, got {current_uidvalidity}. Aborting filing."
                        )
                    target_label = action.label
                    if target_label.lower() == "archive" and "gmail" in (self.host or "").lower():
                        target_label = "[Gmail]/All Mail"
                    is_same_inbox = target_label.lower() == self.folder.lower()
                    quoted_label = _quote_mailbox(target_label)
                    if not is_same_inbox and quoted_label not in created_labels and target_label != "[Gmail]/All Mail":
                        conn.create(quoted_label)
                        created_labels.add(quoted_label)

                    if action.mark_read:
                        seen_status, seen_data = conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                        if seen_status != "OK":
                            raise MailProviderError(
                                f"IMAP UID STORE \\Seen on {uid} failed: {seen_status} {seen_data}"
                            )

                    if action.flag_important:
                        conn.uid("STORE", uid, "+FLAGS", "(\\Flagged)")

                    if not is_same_inbox:
                        copy_status, copy_data = conn.uid("COPY", uid, quoted_label)
                        if copy_status != "OK":
                            raise MailProviderError(
                                f"IMAP UID COPY {uid} -> {target_label!r} failed: {copy_status} {copy_data}"
                            )

                    if action.previous_label and action.previous_label != action.label and action.previous_label.lower() != self.folder.lower():
                        self._remove_from_folder_by_msgid_sync(
                            conn,
                            source_folder=self.folder,
                            uid=uid,
                            target_folder=action.previous_label,
                        )

                    if action.archive_from_inbox:
                        del_status, del_data = conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
                        if del_status != "OK":
                            raise MailProviderError(
                                f"IMAP UID STORE \\Deleted on {uid} failed: {del_status} {del_data}"
                            )
                        expunge_uids.append(uid)

                    outcomes[item_id] = FilingResult(status=action.next_status)
                except Exception as exc:
                    outcomes[item_id] = exc

            if expunge_uids:
                _expunge_uids(conn, expunge_uids)
            return outcomes
        except imaplib.IMAP4.error as exc:
            err = MailProviderError(f"IMAP filing error for {self.email_address}: {exc}")
            for entry in entries:
                outcomes.setdefault(str(entry["item_id"]), err)
            return outcomes
        except OSError as exc:
            err = MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}")
            for entry in entries:
                outcomes.setdefault(str(entry["item_id"]), err)
            return outcomes
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def compose_draft(
        self,
        *,
        body_text: str,
        to: str | None = None,
        cc: str | None = None,
        subject: str | None = None,
        reply_to_ref: str | None = None,
        existing_draft_ref: str | None = None,
    ) -> dict[str, Any]:
        """Create or replace a plain-text draft (brand-new OR Mail-style quoted threaded reply)."""
        password = await self._load_password()
        return await self._run_sync(
            self._compose_draft_sync,
            password=password,
            body_text=body_text,
            to=to,
            cc=cc,
            subject=subject,
            reply_to_ref=reply_to_ref,
            existing_draft_ref=existing_draft_ref,
        )

    def _compose_draft_sync(
        self,
        *,
        password: str,
        body_text: str,
        to: str | None,
        cc: str | None,
        subject: str | None,
        reply_to_ref: str | None,
        existing_draft_ref: str | None,
    ) -> dict[str, Any]:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            drafts_folder = self.drafts_folder or _detect_drafts_folder(conn, self.host)

            final_to = (to or "").strip()
            final_cc = (cc or "").strip() or None
            final_subject = (subject or "").strip()
            final_body = body_text or ""
            in_reply_to: str | None = None
            references: str | None = None

            if reply_to_ref:
                exp_uv, r_uid, r_folder = decode_imap_ref(reply_to_ref)
                sel_st, _ = conn.select(_quote_mailbox(r_folder), readonly=True)
                if sel_st != "OK":
                    raise MailProviderError("Could not open source folder for reply draft.")
                cur_uv = _parse_uidvalidity(conn)
                if cur_uv != exp_uv:
                    raise MailProviderError("IMAP UIDVALIDITY mismatch on reply_to_ref.")
                f_st, f_data = conn.uid("FETCH", r_uid, "(BODY.PEEK[])")
                if f_st != "OK":
                    raise MailProviderError("Could not fetch original message for reply draft.")
                raw_bytes = _extract_raw_rfc822(f_data)
                if not raw_bytes:
                    raise MailProviderError("Original message for reply draft not found.")
                orig_msg = email.message_from_bytes(raw_bytes, policy=policy.default)
                assert isinstance(orig_msg, EmailMessage)
                orig_sender = _decode_hdr(orig_msg.get("From"))
                orig_reply_to = _decode_hdr(orig_msg.get("Reply-To"))
                orig_subject = _decode_hdr(orig_msg.get("Subject")) or "(no subject)"
                orig_date = _decode_hdr(orig_msg.get("Date")) or None
                orig_msgid = (orig_msg.get("Message-ID") or "").strip() or None
                orig_refs = (orig_msg.get("References") or "").strip() or None
                orig_body, _ = _extract_body(orig_msg, 12_000)

                if not final_to:
                    final_to = orig_reply_to or orig_sender
                if not final_subject:
                    final_subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
                if orig_msgid:
                    in_reply_to = orig_msgid
                    if orig_refs:
                        references = orig_refs if orig_msgid in orig_refs else f"{orig_refs} {orig_msgid}"
                    else:
                        references = orig_msgid
                final_body = format_quoted_reply(
                    final_body,
                    original_body=orig_body,
                    original_sender=orig_sender,
                    original_date=orig_date,
                )

            if not final_subject:
                final_subject = "(no subject)"

            msg = EmailMessage()
            msg["From"] = self.email_address
            if final_to:
                msg["To"] = final_to
            if final_cc:
                msg["Cc"] = final_cc
            msg["Subject"] = final_subject
            if in_reply_to:
                msg["In-Reply-To"] = in_reply_to
            if references:
                msg["References"] = references
            msg.set_content(final_body)

            quoted_drafts = _quote_mailbox(drafts_folder)
            status, resp_data = conn.append(
                quoted_drafts,
                "\\Draft",
                imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(),
            )
            if status != "OK":
                raise MailProviderError(f"IMAP APPEND to {drafts_folder!r} failed: {status} {resp_data}")

            draft_uid: str | None = None
            draft_uv: int | None = None
            if resp_data and resp_data[0]:
                decoded = resp_data[0].decode("utf-8", errors="ignore") if isinstance(resp_data[0], bytes) else str(resp_data[0])
                match = re.search(r"APPENDUID\s+(\d+)\s+(\d+)", decoded, re.IGNORECASE)
                if match:
                    draft_uv = int(match.group(1))
                    draft_uid = match.group(2)

            if existing_draft_ref:
                old_uid = ""
                old_folder = drafts_folder
                if ":" in existing_draft_ref:
                    try:
                        _ouv, old_uid, old_folder = decode_imap_ref(existing_draft_ref)
                    except MailProviderError:
                        old_uid = ""
                elif existing_draft_ref.strip().isdigit():
                    old_uid = existing_draft_ref.strip()
                if old_uid and old_uid != draft_uid:
                    try:
                        sel_st, _ = conn.select(_quote_mailbox(old_folder), readonly=False)
                        if sel_st == "OK":
                            conn.uid("STORE", old_uid, "+FLAGS", "(\\Deleted)")
                            _expunge_uids(conn, [old_uid])
                    except Exception as exc:
                        logger.warning("Could not supersede previous IMAP draft UID %s: %s", old_uid, exc)

            draft_ref = (
                encode_imap_ref(draft_uv, draft_uid, drafts_folder)
                if (draft_uv is not None and draft_uid is not None)
                else draft_uid
            )
            return {
                "draft_ref": draft_ref,
                "folder": drafts_folder,
                "to": final_to,
                "subject": final_subject,
                "threaded": bool(in_reply_to),
            }
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP draft error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def create_draft(
        self,
        *,
        external_id: str,
        to_address: str,
        subject: str,
        body_text: str,
        in_reply_to: str | None = None,
        references: str | None = None,
        drafts_folder: str | None = None,
        existing_draft_id: str | None = None,
    ) -> DraftResult:
        del external_id
        password = await self._load_password()
        return await self._run_sync(
            self._create_draft_sync,
            password=password,
            to_address=to_address,
            subject=subject,
            body_text=body_text,
            in_reply_to=in_reply_to,
            references=references,
            drafts_folder=drafts_folder or self.drafts_folder,
            existing_draft_id=existing_draft_id,
        )

    def _create_draft_sync(
        self,
        *,
        password: str,
        to_address: str,
        subject: str,
        body_text: str,
        in_reply_to: str | None,
        references: str | None,
        drafts_folder: str | None,
        existing_draft_id: str | None = None,
    ) -> DraftResult:
        msg = EmailMessage()
        msg["From"] = self.email_address
        msg["To"] = to_address
        msg["Subject"] = subject
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references
        msg.set_content(body_text)

        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            target_folder = drafts_folder or _detect_drafts_folder(conn, self.host)
            quoted_drafts = _quote_mailbox(target_folder)
            status, resp_data = conn.append(
                quoted_drafts,
                "\\Draft",
                imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(),
            )
            if status != "OK":
                raise MailProviderError(
                    f"IMAP APPEND to {target_folder!r} failed: {status} {resp_data}"
                )
            provider_id = None
            if resp_data and resp_data[0]:
                decoded = resp_data[0].decode("utf-8", errors="ignore") if isinstance(resp_data[0], bytes) else str(resp_data[0])
                match = re.search(r"APPENDUID\s+\d+\s+(\d+)", decoded, re.IGNORECASE)
                if match:
                    provider_id = match.group(1)

            old_uid = (existing_draft_id or "").strip()
            if old_uid and old_uid.isdigit() and old_uid != provider_id:
                try:
                    sel_status, _ = conn.select(quoted_drafts, readonly=False)
                    if sel_status == "OK":
                        conn.uid("STORE", old_uid, "+FLAGS", "(\\Deleted)")
                        _expunge_uids(conn, [old_uid])
                except Exception as exc:
                    logger.warning("Could not supersede previous IMAP draft UID %s: %s", old_uid, exc)

            return DraftResult(provider_draft_id=provider_id)
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP draft error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    # --- Layer 2 Helpers: Sent Contacts, Folder Feedback, Draft Drop-Box ---

    async def fetch_sent_contacts(self, *, limit: int = 200) -> list[SentContactEntry]:
        password = await self._load_password()
        return await self._run_sync(self._fetch_sent_contacts_sync, password=password, limit=limit)

    def _fetch_sent_contacts_sync(self, *, password: str, limit: int) -> list[SentContactEntry]:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sent_folder = _detect_special_folders(conn, self.host)["sent"]
            sel_st, _ = conn.select(_quote_mailbox(sent_folder), readonly=True)
            if sel_st != "OK":
                return []
            s_st, s_data = conn.uid("SEARCH", None, "ALL")
            if s_st != "OK" or not s_data or not s_data[0]:
                return []
            uids = sorted((int(u) for u in s_data[0].split() if u.isdigit()), reverse=True)[: max(1, limit)]
            entries: list[SentContactEntry] = []
            self_low = self.email_address.strip().lower()
            for uid in uids:
                f_st, f_data = conn.uid(
                    "FETCH",
                    str(uid),
                    "(BODY.PEEK[HEADER.FIELDS (TO CC DATE MESSAGE-ID)])",
                )
                if f_st != "OK":
                    continue
                raw_hdr = _extract_raw_rfc822(f_data)
                if not raw_hdr:
                    continue
                parsed = email.message_from_bytes(raw_hdr, policy=policy.default)
                sent_at = _parse_received_at(parsed.get("Date"))
                imsg = normalize_msgid(parsed.get("Message-ID"))
                raw_rcpts: list[str] = []
                for hname in ("To", "Cc"):
                    val = parsed.get(hname)
                    if val:
                        raw_rcpts.append(_decode_hdr(val))
                rcpt_pairs = getaddresses(raw_rcpts)
                added_for_msg = False
                for disp, addr in rcpt_pairs:
                    clean_addr = (addr or "").strip().lower()
                    if not clean_addr or "@" not in clean_addr or clean_addr == self_low:
                        continue
                    entries.append(
                        SentContactEntry(
                            email=clean_addr,
                            display_name=(disp or "").strip() or None,
                            sent_at=sent_at,
                            internet_msg_id=imsg if not added_for_msg else None,
                        )
                    )
                    added_for_msg = True
                if not added_for_msg and imsg:
                    entries.append(SentContactEntry(email="", sent_at=sent_at, internet_msg_id=imsg))
            return entries
        except Exception as exc:
            logger.warning("IMAP fetch_sent_contacts failed for %s: %s", self.email_address, exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def scan_folder_feedback(
        self,
        *,
        folder_map: dict[str, str],
        known_items: list[dict[str, Any]],
        folder_ids: dict[str, str] | None = None,
        label_prefix: str = "Atrium",
    ) -> list[FolderFeedbackMove]:
        del folder_ids, label_prefix
        by_msgid: dict[str, dict[str, Any]] = {
            str(normalize_msgid(r.get("internet_msg_id"))): r
            for r in known_items
            if normalize_msgid(r.get("internet_msg_id"))
        }
        if not by_msgid:
            return []
        password = await self._load_password()
        return await self._run_sync(
            self._scan_folder_feedback_sync,
            password=password,
            folder_map=folder_map,
            by_msgid=by_msgid,
        )

    def _scan_folder_feedback_sync(
        self,
        *,
        password: str,
        folder_map: dict[str, str],
        by_msgid: dict[str, dict[str, Any]],
    ) -> list[FolderFeedbackMove]:
        conn: imaplib.IMAP4_SSL | None = None
        present_labels: dict[str, set[str]] = {}
        label_refs: dict[tuple[str, str], str] = {}
        label_to_category: dict[str, str] = {lbl: cat for cat, lbl in folder_map.items()}
        try:
            conn = self._connect_and_login(password)
            for _category, label in folder_map.items():
                sel_st, _ = conn.select(_quote_mailbox(label), readonly=True)
                if sel_st != "OK":
                    continue
                sel_uv = _parse_uidvalidity(conn)
                s_st, s_data = conn.uid("SEARCH", None, "ALL")
                if s_st != "OK" or not s_data or not s_data[0]:
                    continue
                uids = sorted((int(u) for u in s_data[0].split() if u.isdigit()), reverse=True)[:50]
                for uid in uids:
                    f_st, f_data = conn.uid("FETCH", str(uid), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                    if f_st != "OK":
                        continue
                    raw_hdr = _extract_raw_rfc822(f_data)
                    if not raw_hdr:
                        continue
                    imsg = normalize_msgid(email.message_from_bytes(raw_hdr, policy=policy.default).get("Message-ID"))
                    if not imsg:
                        continue
                    matched = by_msgid.get(imsg)
                    if matched is None:
                        continue
                    mid_str = str(matched["id"])
                    present_labels.setdefault(mid_str, set()).add(label)
                    if sel_uv is not None:
                        label_refs[(mid_str, label)] = encode_imap_ref(sel_uv, str(uid), label)

            by_id = {str(r["id"]): r for r in by_msgid.values()}
            moves: list[FolderFeedbackMove] = []
            for item_id, labels_found in present_labels.items():
                row = by_id[item_id]
                prev_label = row.get("filed_label")
                # Guard against dual-labeled Gmail messages: only treat as a user move
                # if the message is no longer present under its previous filed_label.
                if prev_label and prev_label in labels_found:
                    continue
                for lbl in sorted(labels_found):
                    new_cat = label_to_category.get(lbl)
                    if new_cat and new_cat != row.get("category"):
                        moves.append(
                            FolderFeedbackMove(
                                item_id=item_id,
                                new_category=new_cat,
                                new_label=lbl,
                                message_ref=label_refs.get((item_id, lbl)),
                            )
                        )
                        break
            return moves
        except Exception as exc:
            logger.warning("IMAP scan_folder_feedback failed for %s: %s", self.email_address, exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def list_inbox_uids_since(self, *, since: datetime) -> list[str]:
        """List INBOX UIDs (newest first) since `since` strictly read-only for `mail.backfill_sweep`."""
        password = await self._load_password()
        return await self._run_sync(self._list_inbox_uids_since_sync, password=password, since=since)

    def _list_inbox_uids_since_sync(self, *, password: str, since: datetime) -> list[str]:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sel_st, _ = conn.select(_quote_mailbox(self.folder), readonly=True)
            if sel_st != "OK":
                raise MailProviderError(f"IMAP SELECT({self.folder!r}, readonly=True) failed: {sel_st}")
            criteria = f"SINCE {since.astimezone(timezone.utc).strftime('%d-%b-%Y')}"
            s_st, s_data = conn.uid("SEARCH", None, criteria)
            if s_st != "OK":
                raise MailProviderError(f"IMAP UID SEARCH failed ({criteria}): {s_st}")
            raw_uids = s_data[0].split() if s_data and s_data[0] else []
            return [str(u) for u in sorted((int(x) for x in raw_uids if x.isdigit()), reverse=True)]
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def fetch_inbox_messages_by_uids(
        self,
        *,
        uids: list[str],
        max_body_chars: int = 1500,
    ) -> list[RawMessage]:
        """Fetch a bounded batch of INBOX messages strictly read-only (`BODY.PEEK[]`), releasing IMAP afterward."""
        if not uids:
            return []
        password = await self._load_password()
        return await self._run_sync(
            self._fetch_inbox_messages_by_uids_sync,
            password=password,
            uids=uids,
            max_body_chars=max_body_chars,
        )

    def _fetch_inbox_messages_by_uids_sync(
        self,
        *,
        password: str,
        uids: list[str],
        max_body_chars: int,
    ) -> list[RawMessage]:
        conn: imaplib.IMAP4_SSL | None = None
        messages: list[RawMessage] = []
        is_gmail = "gmail" in (self.host or "").lower()
        try:
            conn = self._connect_and_login(password)
            sel_st, _ = conn.select(_quote_mailbox(self.folder), readonly=True)
            if sel_st != "OK":
                raise MailProviderError(f"IMAP SELECT({self.folder!r}, readonly=True) failed: {sel_st}")
            uv = _parse_uidvalidity(conn)
            for uid in uids:
                if not str(uid).isdigit():
                    continue
                f_status, f_data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if f_status != "OK":
                    continue
                raw_bytes = _extract_raw_rfc822(f_data)
                if not raw_bytes:
                    continue
                msg, _truncated = _parse_raw_message_obj(
                    raw_bytes=raw_bytes,
                    uid=uid,
                    uidvalidity=uv,
                    max_body_chars=max_body_chars,
                    is_gmail=is_gmail,
                )
                messages.append(msg)
            return messages
        except MailProviderError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailProviderError(f"IMAP error for {self.email_address}: {exc}") from exc
        except OSError as exc:
            raise MailProviderError(f"IMAP network error for {self.host}:{self.port}: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    async def list_draft_trigger_messages(self, *, folder: str = "Atrium/Draft") -> list[DraftTriggerMessage]:
        password = await self._load_password()
        return await self._run_sync(self._list_draft_trigger_sync, password=password, folder=folder)

    def _list_draft_trigger_sync(self, *, password: str, folder: str) -> list[DraftTriggerMessage]:
        conn: imaplib.IMAP4_SSL | None = None
        try:
            conn = self._connect_and_login(password)
            sel_st, _ = conn.select(_quote_mailbox(folder), readonly=True)
            if sel_st != "OK":
                return []
            uv = _parse_uidvalidity(conn) or 0
            s_st, s_data = conn.uid("SEARCH", None, "ALL")
            if s_st != "OK" or not s_data or not s_data[0]:
                return []
            uids = sorted((int(u) for u in s_data[0].split() if u.isdigit()))[:20]
            triggers: list[DraftTriggerMessage] = []
            for uid in uids:
                f_st, f_data = conn.uid(
                    "FETCH",
                    str(uid),
                    "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])",
                )
                if f_st != "OK":
                    continue
                raw_hdr = _extract_raw_rfc822(f_data)
                if not raw_hdr:
                    continue
                parsed = email.message_from_bytes(raw_hdr, policy=policy.default)
                triggers.append(
                    DraftTriggerMessage(
                        message_ref=encode_imap_ref(uv, uid, folder),
                        folder=folder,
                        external_id=str(uid),
                        internet_msg_id=(parsed.get("Message-ID") or "").strip() or None,
                        sender=_decode_hdr(parsed.get("From")),
                        subject=_decode_hdr(parsed.get("Subject")),
                        uidvalidity=uv,
                    )
                )
            return triggers
        except Exception as exc:
            logger.warning("IMAP list_draft_trigger_messages failed for %s: %s", self.email_address, exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass
