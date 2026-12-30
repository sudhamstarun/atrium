"""Strictly read-only IMAP4_SSL mail provider (e.g. Gmail with App Password in 1Password)."""

from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any

from atrium.core.secrets import SecretStore, SecretStoreError
from atrium.modules.mail.providers.base import (
    FetchResult,
    MailProviderError,
    RawMessage,
    clean_and_truncate,
    make_snippet,
)

logger = logging.getLogger(__name__)

_UIDVALIDITY_RE = re.compile(rb"UIDVALIDITY\s+(\d+)", re.IGNORECASE)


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


def _extract_body(msg: EmailMessage, max_body_chars: int) -> str:
    """Extract preferred plain-text body, falling back to stripped HTML."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ctype = (part.get_content_type() or "").lower()
            if ctype not in {"text/plain", "text/html"}:
                continue
            try:
                content = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                content = payload.decode(charset, errors="replace")
            if not isinstance(content, str):
                continue
            if ctype == "text/plain":
                plain_parts.append(content)
            else:
                html_parts.append(content)
    else:
        ctype = (msg.get_content_type() or "text/plain").lower()
        try:
            content = msg.get_content()
        except Exception:
            payload = msg.get_payload(decode=True) or b""
            charset = msg.get_content_charset() or "utf-8"
            content = payload.decode(charset, errors="replace")
        if isinstance(content, str):
            if ctype == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)

    if plain_parts:
        return clean_and_truncate("\n\n".join(plain_parts), is_html=False, max_chars=max_body_chars)
    if html_parts:
        return clean_and_truncate("\n\n".join(html_parts), is_html=True, max_chars=max_body_chars)
    return ""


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


def _extract_raw_rfc822(fetch_data: Any) -> bytes | None:
    if not fetch_data:
        return None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


class ImapMailProvider:
    """Read-only IMAP4_SSL provider (defaults to Gmail `imap.gmail.com:993`)."""

    def __init__(
        self,
        *,
        email_address: str,
        secret_ref: str,
        secret_store: SecretStore,
        host: str = "imap.gmail.com",
        port: int = 993,
        folder: str = "INBOX",
    ) -> None:
        self.email_address = email_address
        self.secret_ref = secret_ref
        self.secret_store = secret_store
        self.host = host
        self.port = port
        self.folder = folder

    async def fetch_messages(
        self,
        *,
        cursor: dict[str, Any],
        lookback_days: int,
        max_messages: int,
        max_body_chars: int,
    ) -> FetchResult:
        try:
            password = await self.secret_store.get(self.secret_ref)
        except SecretStoreError as exc:
            raise MailProviderError(f"Failed to read IMAP credential from {self.secret_ref!r}: {exc}") from exc
        if not password:
            raise MailProviderError(f"Missing IMAP password at secret reference {self.secret_ref!r}.")

        return await asyncio.to_thread(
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
            conn = imaplib.IMAP4_SSL(self.host, self.port)
            conn.login(self.email_address, password)

            # HARD GUARDRAIL: always open IMAP folders strictly read-only.
            status, _ = conn.select(self.folder, readonly=True)
            if status != "OK":
                raise MailProviderError(f"IMAP SELECT({self.folder!r}, readonly=True) failed: {status}")

            uidvalidity = _parse_uidvalidity(conn)
            prev_uidvalidity = cursor.get("uidvalidity")
            prev_last_uid = int(cursor.get("last_uid") or 0)

            # Reset UID cursor if the server reports a different UIDVALIDITY epoch.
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
            uids = sorted(
                int(u) for u in raw_uids if u.isdigit() and int(u) > prev_last_uid
            )
            if max_messages > 0 and len(uids) > max_messages:
                uids = uids[:max_messages]

            messages: list[RawMessage] = []
            highest_uid = prev_last_uid
            for uid in uids:
                f_status, f_data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if f_status != "OK":
                    logger.warning("IMAP UID FETCH %d failed with status %s", uid, f_status)
                    continue
                raw_bytes = _extract_raw_rfc822(f_data)
                if not raw_bytes:
                    continue
                parsed = email.message_from_bytes(raw_bytes, policy=policy.default)
                assert isinstance(parsed, EmailMessage)
                body_text = _extract_body(parsed, max_body_chars)
                subject = _decode_hdr(parsed.get("Subject")) or "(no subject)"
                sender = _decode_hdr(parsed.get("From")) or "(unknown sender)"
                received_at = _parse_received_at(parsed.get("Date"))
                internet_msg_id = (parsed.get("Message-ID") or "").strip() or None

                messages.append(
                    RawMessage(
                        external_id=str(uid),
                        internet_msg_id=internet_msg_id,
                        sender=sender,
                        subject=subject,
                        body_text=body_text,
                        received_at=received_at,
                        snippet=make_snippet(body_text),
                    )
                )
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
