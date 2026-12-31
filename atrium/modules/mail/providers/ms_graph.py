"""Strictly read-only Microsoft Graph mail provider (Outlook.com & Outlook 365).

Uses `msal.PublicClientApplication` with `SerializableTokenCache` persisted in
1Password via `SecretStore`. Requests strictly the read-only `Mail.Read` scope
(MSAL handles refresh tokens automatically without passing reserved scopes).
"""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any
from urllib.parse import quote

import httpx
import msal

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
    clean_and_truncate,
    detect_bulk_headers,
    extract_https_unsubscribe,
    extract_thread_root_id,
    format_quoted_reply,
    make_snippet,
    normalize_msgid,
    parse_op_item_title,
    parse_sender_identity,
)

logger = logging.getLogger(__name__)

# HARD GUARDRAIL: default scope is strictly read-only.
# Opt-in filing/drafting uses Mail.ReadWrite ONLY via `atrium mail upgrade-outlook`.
# Send scopes and Graph HTTP DELETE calls are strictly forbidden.
GRAPH_READ_ONLY_SCOPES: list[str] = ["Mail.Read"]
GRAPH_FILING_SCOPES: list[str] = ["Mail.ReadWrite"]
GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
DELTA_ENDPOINT = f"{GRAPH_BASE_URL}/me/mailFolders/inbox/messages/delta"
ADMIN_CONSENT_CODE = "AADSTS65001"
IMMUTABLE_ID_PREFER = 'IdType="ImmutableId"'


def _format_msal_error(result: dict[str, Any], tenant: str) -> str:
    err = result.get("error") or "oauth_error"
    desc = result.get("error_description") or str(result)
    if ADMIN_CONSENT_CODE in desc or "admin consent" in desc.lower():
        return (
            f"Microsoft 365 tenant ({tenant!r}) requires IT administrator consent for Mail.Read "
            f"({ADMIN_CONSENT_CODE}). Personal Outlook.com accounts work without admin approval. "
            f"Details: {desc[:300]}"
        )
    return f"Microsoft authentication failed ({err}): {desc[:300]}"


def _build_msal_app(
    *,
    client_id: str,
    tenant: str,
    token_cache: msal.SerializableTokenCache,
) -> msal.PublicClientApplication:
    authority = f"https://login.microsoftonline.com/{tenant}"
    return msal.PublicClientApplication(
        client_id=client_id,
        authority=authority,
        token_cache=token_cache,
    )


async def initiate_device_code_flow(
    *,
    client_id: str,
    tenant: str,
    upgrade_write: bool = False,
) -> tuple[msal.PublicClientApplication, msal.SerializableTokenCache, dict[str, Any]]:
    """Start an OAuth2 Device Code Flow without blocking on user completion."""
    requested_scopes = list(GRAPH_FILING_SCOPES if upgrade_write else GRAPH_READ_ONLY_SCOPES)
    cache = msal.SerializableTokenCache()
    app = _build_msal_app(client_id=client_id, tenant=tenant, token_cache=cache)

    flow = await asyncio.to_thread(app.initiate_device_flow, scopes=requested_scopes)
    if "user_code" not in flow:
        raise MailProviderError(_format_msal_error(flow, tenant))
    return app, cache, flow


async def complete_device_code_flow(
    *,
    app: msal.PublicClientApplication,
    cache: msal.SerializableTokenCache,
    flow: dict[str, Any],
    tenant: str,
    item_title: str,
    secret_store: SecretStore,
) -> tuple[str, dict[str, Any]]:
    """Wait for Device Code Flow completion and persist the MSAL token cache."""
    result = await asyncio.to_thread(app.acquire_token_by_device_flow, flow)
    if "access_token" not in result:
        raise MailProviderError(_format_msal_error(result, tenant))

    secret_ref = await secret_store.put(
        item_title,
        "msal_cache",
        cache.serialize(),
        category="API Credential",
    )
    return secret_ref, result


async def run_device_code_flow(
    *,
    client_id: str,
    tenant: str,
    label: str,
    secret_store: SecretStore,
    scopes: list[str] | None = None,
    item_title: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Interactive OAuth2 Device Code Flow saving the MSAL token cache into 1Password."""
    requested_scopes = list(scopes or GRAPH_READ_ONLY_SCOPES)
    cache = msal.SerializableTokenCache()
    app = _build_msal_app(client_id=client_id, tenant=tenant, token_cache=cache)

    flow = await asyncio.to_thread(app.initiate_device_flow, scopes=requested_scopes)
    if "user_code" not in flow:
        raise MailProviderError(_format_msal_error(flow, tenant))

    print(flow.get("message") or f"Go to {flow.get('verification_uri')} and enter {flow['user_code']}")
    result = await asyncio.to_thread(app.acquire_token_by_device_flow, flow)
    if "access_token" not in result:
        raise MailProviderError(_format_msal_error(result, tenant))

    target_title = item_title or f"Mail - {label}"
    secret_ref = await secret_store.put(
        target_title,
        "msal_cache",
        cache.serialize(),
        category="API Credential",
    )
    return secret_ref, result


async def run_upgrade_device_code_flow(
    *,
    client_id: str,
    tenant: str,
    label: str,
    secret_store: SecretStore,
    item_title: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Opt-in Device Code re-auth requesting `Mail.ReadWrite` for filing/drafts (never sends)."""
    return await run_device_code_flow(
        client_id=client_id,
        tenant=tenant,
        label=label,
        secret_store=secret_store,
        scopes=GRAPH_FILING_SCOPES,
        item_title=item_title,
    )


def _format_recipients(recipients: Any) -> str | None:
    if not isinstance(recipients, list) or not recipients:
        return None
    formatted: list[str] = []
    for entry in recipients:
        if not isinstance(entry, dict):
            continue
        email_obj = entry.get("emailAddress") or {}
        name = (email_obj.get("name") or "").strip()
        addr = (email_obj.get("address") or "").strip()
        if name and addr:
            formatted.append(f"{name} <{addr}>")
        elif addr or name:
            formatted.append(addr or name)
    return ", ".join(formatted) if formatted else None


def _extract_reply_to(msg: dict[str, Any]) -> str | None:
    raw = msg.get("replyTo")
    if not isinstance(raw, list):
        return None
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        addr = ((entry.get("emailAddress") or {}).get("address") or "").strip().lower()
        if addr and "@" in addr:
            return addr
    return None


def _format_sender(msg: dict[str, Any]) -> str:
    sender_obj = (msg.get("from") or {}).get("emailAddress") or {}
    name = (sender_obj.get("name") or "").strip()
    address = (sender_obj.get("address") or "").strip()
    if name and address:
        return f"{name} <{address}>"
    return address or name or "(unknown sender)"


def _extract_graph_headers(msg: dict[str, Any]) -> tuple[bool, str | None, str | None, str | None]:
    raw_headers = msg.get("internetMessageHeaders") or []
    hdr_map: dict[str, str] = {}
    if isinstance(raw_headers, list):
        for entry in raw_headers:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip().lower()
            val = str(entry.get("value") or "").strip()
            if name and val and name not in hdr_map:
                hdr_map[name] = val
    list_unsub = hdr_map.get("list-unsubscribe")
    is_bulk = detect_bulk_headers(
        list_unsubscribe=list_unsub,
        precedence=hdr_map.get("precedence"),
        auto_submitted=hdr_map.get("auto-submitted"),
    )
    return (
        is_bulk,
        extract_https_unsubscribe(list_unsub),
        hdr_map.get("in-reply-to"),
        hdr_map.get("references"),
    )


def _classify_graph_folder_role(name: str, label_prefix: str = "Atrium") -> str:
    low = (name or "").strip().lower()
    if low == "inbox":
        return "inbox"
    if low in {"sent items", "sent"}:
        return "sent"
    if low == "drafts":
        return "drafts"
    if low in {"deleted items", "trash"}:
        return "trash"
    if low in {"junk email", "junk", "spam"}:
        return "junk"
    if low == "archive":
        return "archive"
    prefix_low = (label_prefix or "Atrium").strip().lower()
    if low == prefix_low or low.startswith(f"{prefix_low}/"):
        return "atrium"
    return "custom"


def _recipient_entries(raw: str | None) -> list[dict[str, Any]]:
    if not raw or not raw.strip():
        return []
    out: list[dict[str, Any]] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        disp, parsed_addr = parseaddr(cleaned)
        addr = (parsed_addr or "").strip()
        if not addr or "@" not in addr:
            parsed_email, _ = parse_sender_identity(cleaned)
            addr = parsed_email or (cleaned if "@" in cleaned else "")
        if not addr:
            continue
        email_obj: dict[str, Any] = {"address": addr}
        if disp and disp.strip():
            email_obj["name"] = disp.strip()
        out.append({"emailAddress": email_obj})
    return out


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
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


class MsGraphMailProvider:
    """Read-only Outlook.com / Microsoft 365 provider backed by Graph Delta Queries."""

    def __init__(
        self,
        *,
        label: str,
        email_address: str,
        secret_ref: str,
        client_id_ref: str,
        secret_store: SecretStore,
        tenant: str = "common",
        graph_scope_mode: str = "read_only",
        label_prefix: str = "Atrium",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.label = label
        self.email_address = email_address
        self.secret_ref = secret_ref
        self.client_id_ref = client_id_ref
        self.secret_store = secret_store
        self.tenant = tenant
        self.graph_scope_mode = graph_scope_mode
        self.label_prefix = label_prefix
        self._transport = transport

    def _headers(self, access_token: str, *, text_body: bool = False, json_body: bool = False) -> dict[str, str]:
        prefer = f'{IMMUTABLE_ID_PREFER}, outlook.body-content-type="text"' if text_body else IMMUTABLE_ID_PREFER
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Prefer": prefer,
            "Accept": "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _read_scopes(self) -> list[str]:
        return list(GRAPH_FILING_SCOPES if self.graph_scope_mode == "read_write" else GRAPH_READ_ONLY_SCOPES)

    async def _acquire_access_token(self, scopes: list[str] | None = None) -> str:
        requested_scopes = list(scopes or self._read_scopes())
        try:
            client_id = await self.secret_store.get(self.client_id_ref)
            raw_cache = await self.secret_store.get(self.secret_ref)
        except SecretStoreError as exc:
            raise MailProviderError(f"Failed to read Microsoft credentials from SecretStore: {exc}") from exc

        if client_id:
            # Defensively strip stray terminal/control chars pasted into 1Password (e.g. \x1b\t).
            client_id = "".join(ch for ch in client_id if ch.isprintable() and not ch.isspace())
        if not client_id:
            raise MailProviderError(
                f"Missing Microsoft Entra client_id at {self.client_id_ref!r}."
            )
        if not raw_cache:
            raise MailProviderError(
                f"Missing MSAL token cache at {self.secret_ref!r}. "
                f"Re-run `atrium mail add-outlook --label {self.label} ...`."
            )

        cache = msal.SerializableTokenCache()
        try:
            cache.deserialize(raw_cache)
        except Exception as exc:
            raise MailProviderError(f"Corrupt MSAL token cache at {self.secret_ref!r}: {exc}") from exc

        app = _build_msal_app(client_id=client_id, tenant=self.tenant, token_cache=cache)
        accounts = app.get_accounts(username=self.email_address) or app.get_accounts()
        if not accounts:
            raise MailProviderError(
                f"No cached Microsoft account found for {self.email_address!r}. "
                f"Re-run `atrium mail add-outlook --label {self.label} ...`."
            )

        result = await asyncio.to_thread(
            app.acquire_token_silent,
            scopes=requested_scopes,
            account=accounts[0],
        )
        # Fallback for read calls only: if cached token only has Mail.Read (pre-upgrade), use Mail.Read.
        if (
            scopes is None
            and (not result or "access_token" not in result)
            and requested_scopes != GRAPH_READ_ONLY_SCOPES
        ):
            result = await asyncio.to_thread(
                app.acquire_token_silent,
                scopes=list(GRAPH_READ_ONLY_SCOPES),
                account=accounts[0],
            )
        if cache.has_state_changed:
            item_title = parse_op_item_title(self.secret_ref, f"Mail - {self.label}")
            await self.secret_store.put(
                item_title,
                "msal_cache",
                cache.serialize(),
                category="API Credential",
            )

        if not result or "access_token" not in result:
            raise MailProviderError(_format_msal_error(result or {"error": "silent_refresh_failed"}, self.tenant))
        return str(result["access_token"])

    async def fetch_messages(
        self,
        *,
        cursor: dict[str, Any],
        lookback_days: int,
        max_messages: int,
        max_body_chars: int,
    ) -> FetchResult:
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token, text_body=True)

        def _initial_delta_url() -> str:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            flt = quote(f"receivedDateTime ge {since_iso}", safe="")
            sel = (
                "id,internetMessageId,subject,from,replyTo,toRecipients,ccRecipients,"
                "receivedDateTime,bodyPreview,body,internetMessageHeaders,webLink,hasAttachments"
            )
            return f"{DELTA_ENDPOINT}?$filter={flt}&$select={sel}&$top={min(max_messages, 50)}"

        resume_next_link = cursor.get("next_link")
        delta_link = cursor.get("delta_link")
        used_saved_cursor = bool(resume_next_link or delta_link)
        if resume_next_link:
            next_url: str | None = str(resume_next_link)
        elif delta_link:
            next_url = str(delta_link)
        else:
            next_url = _initial_delta_url()

        messages: list[RawMessage] = []
        removed_external_ids: list[str] = []
        new_delta_link: str | None = delta_link
        new_next_link: str | None = None
        cursor_reset_done = False

        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            while next_url and len(messages) < max_messages:
                try:
                    resp = await client.get(next_url, headers=headers)
                except httpx.HTTPError as exc:
                    raise MailProviderError(f"Microsoft Graph request error: {exc}") from exc

                if resp.status_code == 410 and used_saved_cursor and not cursor_reset_done:
                    # Exchange expired the delta generation (e.g. after a bulk archive/move).
                    # Reset once to a fresh lookback delta query cleanly.
                    logger.warning(
                        "Microsoft Graph 410 SyncStateNotFound for %s; resetting delta cursor.",
                        self.label,
                    )
                    cursor_reset_done = True
                    used_saved_cursor = False
                    resume_next_link = None
                    new_delta_link = None
                    new_next_link = None
                    messages.clear()
                    removed_external_ids.clear()
                    next_url = _initial_delta_url()
                    continue

                if resp.status_code == 401:
                    raise MailProviderError("Microsoft Graph returned 401 Unauthorized (token expired/revoked).")
                if resp.status_code == 403:
                    body_text = resp.text[:300]
                    if ADMIN_CONSENT_CODE in body_text or "consent" in body_text.lower():
                        raise MailProviderError(
                            f"Microsoft Graph 403: tenant ({self.tenant!r}) requires IT admin consent for Mail.Read."
                        )
                    raise MailProviderError(f"Microsoft Graph 403 Forbidden: {body_text}")
                if resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph returned HTTP {resp.status_code}: {resp.text[:300]}"
                    )

                data = resp.json()
                items = data.get("value") or []
                has_next_link = bool(data.get("@odata.nextLink"))
                exhausted_page = False
                for idx, item in enumerate(items):
                    msg_id = str(item.get("id") or "")
                    if "@removed" in item:
                        if msg_id:
                            removed_external_ids.append(msg_id)
                        continue
                    if not msg_id:
                        continue
                    body_obj = item.get("body") or {}
                    content_type = (body_obj.get("contentType") or "text").lower()
                    raw_content = body_obj.get("content") or item.get("bodyPreview") or ""
                    body_text = clean_and_truncate(
                        raw_content,
                        is_html=(content_type == "html"),
                        max_chars=max_body_chars,
                    )
                    snippet = (item.get("bodyPreview") or "").strip() or make_snippet(body_text)
                    formatted_sender = _format_sender(item)
                    raw_addr = ((item.get("from") or {}).get("emailAddress") or {}).get("address") or ""
                    sender_email, sender_domain = parse_sender_identity(raw_addr or formatted_sender)
                    is_bulk, unsubscribe_url, in_reply_to, references = _extract_graph_headers(item)
                    imsg_id = item.get("internetMessageId")
                    thread_root_id = extract_thread_root_id(imsg_id, in_reply_to, references)
                    raw_web_link = str(item.get("webLink") or "").strip()
                    web_link = raw_web_link if raw_web_link.lower().startswith("https://") else None
                    messages.append(
                        RawMessage(
                            external_id=msg_id,
                            internet_msg_id=imsg_id,
                            in_reply_to=in_reply_to,
                            references=references,
                            thread_root_id=thread_root_id,
                            sender=formatted_sender,
                            sender_email=sender_email,
                            sender_domain=sender_domain,
                            reply_to=_extract_reply_to(item),
                            to_addresses=_format_recipients(item.get("toRecipients")),
                            cc_addresses=_format_recipients(item.get("ccRecipients")),
                            web_link=web_link,
                            has_attachments=bool(item.get("hasAttachments")),
                            is_bulk=is_bulk,
                            unsubscribe_url=unsubscribe_url,
                            subject=(item.get("subject") or "").strip() or "(no subject)",
                            body_text=body_text,
                            received_at=item.get("receivedDateTime"),
                            snippet=make_snippet(snippet),
                        )
                    )
                    # Stop early only when a nextLink exists; on the final page (no nextLink),
                    # consume the already-fetched items so @odata.deltaLink advances cleanly.
                    if len(messages) >= max_messages and has_next_link:
                        exhausted_page = idx < len(items) - 1
                        break

                if has_next_link:
                    next_url = str(data["@odata.nextLink"])
                    if len(messages) >= max_messages:
                        new_next_link = next_url if not exhausted_page else (resume_next_link or next_url)
                else:
                    next_url = None
                    if data.get("@odata.deltaLink"):
                        new_delta_link = str(data["@odata.deltaLink"])
                        new_next_link = None

        new_cursor: dict[str, Any] = {}
        if new_delta_link:
            new_cursor["delta_link"] = new_delta_link
        if new_next_link:
            new_cursor["next_link"] = new_next_link
        return FetchResult(
            messages=messages,
            cursor=new_cursor,
            removed_external_ids=removed_external_ids,
        )

    def _require_write_scope(self) -> None:
        if self.graph_scope_mode != "read_write":
            raise MailProviderError(
                f"Outlook account {self.label!r} is in read-only mode (Mail.Read). "
                f"Run `atrium mail upgrade-outlook --label {self.label}` to opt into Mail.ReadWrite "
                "for filing and drafts."
            )

    async def _ensure_folder_id(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        folder_name: str,
        cached_ids: dict[str, str],
    ) -> tuple[str, dict[str, str]]:
        updated = dict(cached_ids)
        if folder_name in updated and updated[folder_name]:
            return updated[folder_name], updated

        list_url = f"{GRAPH_BASE_URL}/me/mailFolders/msgfolderroot/childFolders?$top=100&$select=id,displayName"
        resp = await client.get(list_url, headers=headers)
        if resp.status_code >= 400:
            raise MailProviderError(
                f"Microsoft Graph list childFolders failed (HTTP {resp.status_code}): {resp.text[:300]}"
            )
        for folder in (resp.json().get("value") or []):
            name = (folder.get("displayName") or "").strip()
            fid = str(folder.get("id") or "")
            if name and fid:
                updated[name] = fid
        if folder_name in updated:
            return updated[folder_name], updated

        create_url = f"{GRAPH_BASE_URL}/me/mailFolders"
        c_resp = await client.post(create_url, headers=headers, json={"displayName": folder_name})
        if c_resp.status_code >= 400:
            raise MailProviderError(
                f"Microsoft Graph create folder {folder_name!r} failed "
                f"(HTTP {c_resp.status_code}): {c_resp.text[:300]}"
            )
        new_folder_id = str(c_resp.json().get("id") or "")
        if not new_folder_id:
            raise MailProviderError(f"Microsoft Graph returned empty folder id for {folder_name!r}.")
        updated[folder_name] = new_folder_id
        return new_folder_id, updated

    async def ensure_master_categories(self, categories: list[dict[str, str]]) -> None:
        """Create color-coded Outlook Master Categories if missing (for Outlook Android/Web)."""
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = self._headers(access_token, json_body=True)
        url = f"{GRAPH_BASE_URL}/me/outlook/masterCategories"
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph list masterCategories failed (HTTP {resp.status_code}): {resp.text[:300]}"
                )
            existing = {
                (c.get("displayName") or "").strip().lower()
                for c in (resp.json().get("value") or [])
                if isinstance(c, dict)
            }
            for cat in categories:
                name = (cat.get("displayName") or "").strip()
                color = (cat.get("color") or "preset12").strip()
                if not name or name.lower() in existing:
                    continue
                c_resp = await client.post(
                    url,
                    headers=headers,
                    json={"displayName": name, "color": color},
                )
                # 409 means another client created it concurrently; ignore safely.
                if c_resp.status_code >= 400 and c_resp.status_code != 409:
                    raise MailProviderError(
                        f"Microsoft Graph create masterCategory {name!r} failed "
                        f"(HTTP {c_resp.status_code}): {c_resp.text[:300]}"
                    )
                existing.add(name.lower())

    async def _ensure_nested_folder_id(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        parent_name: str,
        child_name: str,
        cached_ids: dict[str, str],
    ) -> tuple[str, dict[str, str]]:
        """Ensure nested `parent_name / child_name` folder exists under msgfolderroot."""
        updated = dict(cached_ids)
        nested_key = f"{parent_name}/{child_name}"
        if nested_key in updated and updated[nested_key]:
            return updated[nested_key], updated

        parent_id, updated = await self._ensure_folder_id(client, headers, parent_name, updated)

        list_url = (
            f"{GRAPH_BASE_URL}/me/mailFolders/{quote(parent_id, safe='')}/childFolders"
            "?$top=100&$select=id,displayName"
        )
        resp = await client.get(list_url, headers=headers)
        if resp.status_code >= 400:
            raise MailProviderError(
                f"Microsoft Graph list childFolders of {parent_name!r} failed "
                f"(HTTP {resp.status_code}): {resp.text[:300]}"
            )
        for folder in (resp.json().get("value") or []):
            name = (folder.get("displayName") or "").strip()
            fid = str(folder.get("id") or "")
            if name and fid:
                updated[f"{parent_name}/{name}"] = fid
        if nested_key in updated:
            return updated[nested_key], updated

        create_url = f"{GRAPH_BASE_URL}/me/mailFolders/{quote(parent_id, safe='')}/childFolders"
        c_resp = await client.post(create_url, headers=headers, json={"displayName": child_name})
        if c_resp.status_code >= 400:
            raise MailProviderError(
                f"Microsoft Graph create nested folder {nested_key!r} failed "
                f"(HTTP {c_resp.status_code}): {c_resp.text[:300]}"
            )
        new_folder_id = str(c_resp.json().get("id") or "")
        if not new_folder_id:
            raise MailProviderError(f"Microsoft Graph returned empty folder id for {nested_key!r}.")
        updated[nested_key] = new_folder_id
        return new_folder_id, updated

    async def apply_filing(
        self,
        *,
        external_id: str,
        action: FilingAction,
        expected_uidvalidity: int | None = None,
        folder_ids: dict[str, str] | None = None,
    ) -> FilingResult:
        del expected_uidvalidity  # IMAP only
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = self._headers(access_token, json_body=True)
        category_tag = action.folder_name.replace(" - ", ": ")
        patch_payload: dict[str, Any] = {"categories": [category_tag]}
        if action.mark_read:
            patch_payload["isRead"] = True
        if action.flag_important:
            patch_payload["flag"] = {"flagStatus": "flagged"}

        updated_folder_ids: dict[str, str] | None = None
        moved_external_id: str | None = None
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            msg_url = f"{GRAPH_BASE_URL}/me/messages/{quote(external_id, safe='')}"
            p_resp = await client.patch(msg_url, headers=headers, json=patch_payload)
            if p_resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph PATCH message failed (HTTP {p_resp.status_code}): {p_resp.text[:300]}"
                )

            if action.archive_from_inbox:
                if action.nested_folder and action.parent_folder and action.child_folder:
                    dest_id, updated_folder_ids = await self._ensure_nested_folder_id(
                        client,
                        headers,
                        action.parent_folder,
                        action.child_folder,
                        dict(folder_ids or {}),
                    )
                elif action.folder_name.lower() == "archive":
                    dest_id = "archive"
                else:
                    dest_id, updated_folder_ids = await self._ensure_folder_id(
                        client,
                        headers,
                        action.folder_name,
                        dict(folder_ids or {}),
                    )
                move_url = f"{msg_url}/move"
                m_resp = await client.post(move_url, headers=headers, json={"destinationId": dest_id})
                if m_resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph move failed (HTTP {m_resp.status_code}): {m_resp.text[:300]}"
                    )
                try:
                    moved_payload = m_resp.json()
                    if isinstance(moved_payload, dict) and moved_payload.get("id"):
                        moved_external_id = str(moved_payload["id"])
                except ValueError:
                    moved_external_id = None

        return FilingResult(
            status=action.next_status,
            folder_ids=updated_folder_ids,
            moved_external_id=moved_external_id,
        )

    async def scan_folder_feedback(
        self,
        *,
        folder_map: dict[str, str],
        known_items: list[dict[str, Any]],
        folder_ids: dict[str, str] | None = None,
        label_prefix: str = "Atrium",
    ) -> list[FolderFeedbackMove]:
        """Read-only scan of Outlook Atrium subfolders to detect user drag-and-drop moves."""
        cached = dict(folder_ids or {})
        by_ext: dict[str, dict[str, Any]] = {
            str(r["external_id"]): r for r in known_items if r.get("external_id")
        }
        by_msgid: dict[str, dict[str, Any]] = {
            str(r["internet_msg_id"]).strip().lower(): r
            for r in known_items
            if r.get("internet_msg_id")
        }
        if not by_ext and not by_msgid:
            return []

        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        moves: list[FolderFeedbackMove] = []
        seen_item_ids: set[str] = set()

        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            # Discover any uncached Atrium/* subfolders so user drags into fresh folders are detected.
            missing_any = any(
                not (cached.get(lbl) or cached.get(lbl.replace("/", " - ")))
                for lbl in folder_map.values()
            )
            if missing_any:
                try:
                    root_url = f"{GRAPH_BASE_URL}/me/mailFolders/msgfolderroot/childFolders?$top=100&$select=id,displayName"
                    r_resp = await client.get(root_url, headers=headers)
                    if r_resp.status_code < 400:
                        prefix_low = (label_prefix or "Atrium").strip().lower()
                        parent_id = None
                        for f in r_resp.json().get("value") or []:
                            fname = (f.get("displayName") or "").strip()
                            fid = str(f.get("id") or "")
                            if fname and fid:
                                cached.setdefault(fname, fid)
                                if fname.lower() == prefix_low:
                                    parent_id = fid
                        if parent_id:
                            c_url = (
                                f"{GRAPH_BASE_URL}/me/mailFolders/{quote(parent_id, safe='')}/childFolders"
                                "?$top=100&$select=id,displayName"
                            )
                            c_resp = await client.get(c_url, headers=headers)
                            if c_resp.status_code < 400:
                                for cf in c_resp.json().get("value") or []:
                                    cname = (cf.get("displayName") or "").strip()
                                    cfid = str(cf.get("id") or "")
                                    if cname and cfid:
                                        cached[f"{label_prefix}/{cname}"] = cfid
                except Exception:
                    pass

            for category, label in folder_map.items():
                flat_name = label.replace("/", " - ")
                fid = cached.get(label) or cached.get(flat_name)
                if not fid:
                    continue
                url = (
                    f"{GRAPH_BASE_URL}/me/mailFolders/{quote(fid, safe='')}/messages"
                    "?$top=30&$select=id,internetMessageId"
                )
                resp = await client.get(url, headers=headers)
                if resp.status_code >= 400:
                    continue
                for msg in (resp.json().get("value") or []):
                    mid = str(msg.get("id") or "")
                    imsg = str(msg.get("internetMessageId") or "").strip().lower()
                    matched = by_ext.get(mid) or (by_msgid.get(imsg) if imsg else None)
                    if matched is None:
                        continue
                    item_id = str(matched["id"])
                    if item_id in seen_item_ids:
                        continue
                    if matched.get("category") != category:
                        seen_item_ids.add(item_id)
                        moves.append(
                            FolderFeedbackMove(
                                item_id=item_id,
                                new_category=category,
                                new_label=label,
                                moved_external_id=mid or None,
                                message_ref=mid or None,
                            )
                        )
        return moves

    async def create_draft(
        self,
        *,
        external_id: str,
        to_address: str,
        subject: str,
        body_text: str,
        in_reply_to: str | None = None,
        references: str | None = None,
        existing_draft_id: str | None = None,
    ) -> DraftResult:
        del in_reply_to, references  # Graph createReply preserves thread metadata
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = self._headers(access_token, json_body=True)
        patch_payload: dict[str, Any] = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body_text},
        }
        clean_to = (to_address or "").strip()
        if clean_to:
            addrs = [a.strip() for a in clean_to.split(",") if a.strip()]
            if addrs:
                patch_payload["toRecipients"] = [
                    {"emailAddress": {"address": addr}} for addr in addrs
                ]

        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            if existing_draft_id:
                existing_url = f"{GRAPH_BASE_URL}/me/messages/{quote(existing_draft_id, safe='')}"
                upd_resp = await client.patch(existing_url, headers=headers, json=patch_payload)
                if upd_resp.status_code < 400:
                    return DraftResult(provider_draft_id=existing_draft_id)
                if upd_resp.status_code != 404:
                    raise MailProviderError(
                        f"Microsoft Graph draft PATCH failed (HTTP {upd_resp.status_code}): {upd_resp.text[:300]}"
                    )

            reply_url = f"{GRAPH_BASE_URL}/me/messages/{quote(external_id, safe='')}/createReply"
            r_resp = await client.post(reply_url, headers=headers, json={})
            if r_resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph createReply failed (HTTP {r_resp.status_code}): {r_resp.text[:300]}"
                )
            draft_id = str(r_resp.json().get("id") or "")
            if not draft_id:
                raise MailProviderError("Microsoft Graph createReply returned empty draft id.")

            patch_url = f"{GRAPH_BASE_URL}/me/messages/{quote(draft_id, safe='')}"
            p_resp = await client.patch(
                patch_url,
                headers=headers,
                json=patch_payload,
            )
            if p_resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph draft PATCH failed (HTTP {p_resp.status_code}): {p_resp.text[:300]}"
                )
            return DraftResult(provider_draft_id=draft_id)

    # --- Layer 1: Live Read & Safe Write Primitives (Prefer: IdType="ImmutableId") ---

    async def _resolve_folder_path(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        folder_path: str,
        *,
        create: bool = False,
    ) -> str | None:
        raw = (folder_path or "").strip()
        if not raw:
            return None
        well_known = {
            "inbox": "inbox",
            "sent": "sentitems",
            "sent items": "sentitems",
            "drafts": "drafts",
            "archive": "archive",
            "trash": "deleteditems",
            "deleted items": "deleteditems",
            "junk": "junkemail",
            "junk email": "junkemail",
        }
        low = raw.lower()
        if low in well_known:
            return well_known[low]

        if "/" in raw:
            parent_name, child_name = raw.split("/", 1)
            parent_name = parent_name.strip()
            child_name = child_name.strip()
            if create:
                fid, _ = await self._ensure_nested_folder_id(client, headers, parent_name, child_name, {})
                return fid
            # Read-only lookup
            l_url = f"{GRAPH_BASE_URL}/me/mailFolders/msgfolderroot/childFolders?$top=100&$select=id,displayName"
            resp = await client.get(l_url, headers=headers)
            if resp.status_code >= 400:
                return None
            parent_id = None
            for f in resp.json().get("value") or []:
                if (f.get("displayName") or "").strip().lower() == parent_name.lower():
                    parent_id = str(f.get("id") or "")
                    break
            if not parent_id:
                return None
            c_url = f"{GRAPH_BASE_URL}/me/mailFolders/{quote(parent_id, safe='')}/childFolders?$top=100&$select=id,displayName"
            c_resp = await client.get(c_url, headers=headers)
            if c_resp.status_code >= 400:
                return None
            for f in c_resp.json().get("value") or []:
                if (f.get("displayName") or "").strip().lower() == child_name.lower():
                    return str(f.get("id") or "")
            return None

        if create:
            fid, _ = await self._ensure_folder_id(client, headers, raw, {})
            return fid
        l_url = f"{GRAPH_BASE_URL}/me/mailFolders/msgfolderroot/childFolders?$top=100&$select=id,displayName"
        resp = await client.get(l_url, headers=headers)
        if resp.status_code >= 400:
            return None
        for f in resp.json().get("value") or []:
            if (f.get("displayName") or "").strip().lower() == low:
                return str(f.get("id") or "")
        return None

    async def list_folders(self) -> list[FolderInfo]:
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        folders: list[FolderInfo] = []
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            url = (
                f"{GRAPH_BASE_URL}/me/mailFolders/msgfolderroot/childFolders"
                "?$top=100&$select=id,displayName,totalItemCount,unreadItemCount,childFolderCount"
            )
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph list_folders failed (HTTP {resp.status_code}): {resp.text[:300]}"
                )
            for item in resp.json().get("value") or []:
                name = (item.get("displayName") or "").strip()
                fid = str(item.get("id") or "")
                if not name:
                    continue
                folders.append(
                    FolderInfo(
                        name=name,
                        role=_classify_graph_folder_role(name, self.label_prefix),
                        total_count=int(item.get("totalItemCount") or 0),
                        unread_count=int(item.get("unreadItemCount") or 0),
                        folder_id=fid or None,
                    )
                )
                if int(item.get("childFolderCount") or 0) > 0 and fid:
                    c_url = (
                        f"{GRAPH_BASE_URL}/me/mailFolders/{quote(fid, safe='')}/childFolders"
                        "?$top=100&$select=id,displayName,totalItemCount,unreadItemCount"
                    )
                    c_resp = await client.get(c_url, headers=headers)
                    if c_resp.status_code < 400:
                        for child in c_resp.json().get("value") or []:
                            c_name = (child.get("displayName") or "").strip()
                            if not c_name:
                                continue
                            full_name = f"{name}/{c_name}"
                            folders.append(
                                FolderInfo(
                                    name=full_name,
                                    role=_classify_graph_folder_role(full_name, self.label_prefix),
                                    total_count=int(child.get("totalItemCount") or 0),
                                    unread_count=int(child.get("unreadItemCount") or 0),
                                    folder_id=str(child.get("id") or "") or None,
                                )
                            )
        return folders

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
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        top = max(1, min(int(limit), 100))
        sel = (
            "id,internetMessageId,subject,from,toRecipients,receivedDateTime,bodyPreview,"
            "isRead,flag,hasAttachments,categories,parentFolderId"
        )
        filters: list[str] = []
        if since and since.strip():
            filters.append(f"receivedDateTime ge {since.strip()}")
        if before and before.strip():
            filters.append(f"receivedDateTime le {before.strip()}")
        if unread is True:
            filters.append("isRead eq false")
        elif unread is False:
            filters.append("isRead eq true")
        if flagged is True:
            filters.append("flag/flagStatus eq 'flagged'")
        elif flagged is False:
            filters.append("flag/flagStatus eq 'notFlagged'")

        search_terms: list[str] = []
        if query and query.strip():
            search_terms.append(query.strip())
        if from_addr and from_addr.strip():
            search_terms.append(f"from:{from_addr.strip()}")
        if to_addr and to_addr.strip():
            search_terms.append(f"to:{to_addr.strip()}")
        if subject and subject.strip():
            search_terms.append(f"subject:{subject.strip()}")

        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            excluded_folder_ids: set[str] = set()
            if folder and folder.strip():
                fid = await self._resolve_folder_path(client, headers, folder.strip(), create=False)
                if not fid:
                    return []
                base = f"{GRAPH_BASE_URL}/me/mailFolders/{quote(fid, safe='')}/messages"
            else:
                base = f"{GRAPH_BASE_URL}/me/messages"
                # Resolve Deleted Items & Junk Email IDs so global search excludes Trash/Junk.
                try:
                    rf_resp = await client.get(
                        f"{GRAPH_BASE_URL}/me/mailFolders/msgfolderroot/childFolders?$top=100&$select=id,displayName",
                        headers=headers,
                    )
                    if rf_resp.status_code < 400:
                        for f in rf_resp.json().get("value") or []:
                            role = _classify_graph_folder_role(str(f.get("displayName") or ""), self.label_prefix)
                            if role in {"trash", "junk"} and f.get("id"):
                                excluded_folder_ids.add(str(f["id"]))
                except Exception:
                    pass

            has_client_filters = bool(search_terms and (filters or excluded_folder_ids)) or bool(excluded_folder_ids)
            fetch_top = min(100, max(top * 3, top)) if has_client_filters else top
            params: list[str] = [f"$select={sel}", f"$top={fetch_top}"]
            if search_terms:
                search_str = " ".join(search_terms).replace('"', "")
                params.append(f"$search={quote(chr(34) + search_str + chr(34), safe='')}")
                headers["ConsistencyLevel"] = "eventual"
            else:
                if filters:
                    params.append(f"$filter={quote(' and '.join(filters), safe='')}")
                params.append("$orderby=receivedDateTime desc")

            url = f"{base}?{'&'.join(params)}"
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph find_messages failed (HTTP {resp.status_code}): {resp.text[:300]}"
                )

            since_dt = _parse_iso_dt(since)
            before_dt = _parse_iso_dt(before)
            results: list[LiveMessageSummary] = []
            for item in resp.json().get("value") or []:
                mid = str(item.get("id") or "")
                if not mid:
                    continue
                parent_fid = str(item.get("parentFolderId") or "")
                if excluded_folder_ids and parent_fid in excluded_folder_ids:
                    continue
                is_unread = not bool(item.get("isRead"))
                flag_obj = item.get("flag") or {}
                is_flagged = str(flag_obj.get("flagStatus") or "").lower() == "flagged"
                if unread is not None and is_unread != unread:
                    continue
                if flagged is not None and is_flagged != flagged:
                    continue
                rec_iso = item.get("receivedDateTime")
                if since_dt is not None or before_dt is not None:
                    rec_dt = _parse_iso_dt(rec_iso)
                    if since_dt is not None and (rec_dt is None or rec_dt < since_dt):
                        continue
                    if before_dt is not None and (rec_dt is None or rec_dt > before_dt):
                        continue
                results.append(
                    LiveMessageSummary(
                        message_ref=mid,
                        folder=folder.strip() if (folder and folder.strip()) else parent_fid,
                        sender=_format_sender(item),
                        to_addresses=_format_recipients(item.get("toRecipients")),
                        subject=(item.get("subject") or "").strip() or "(no subject)",
                        received_at=rec_iso,
                        snippet=make_snippet(str(item.get("bodyPreview") or "")),
                        unread=is_unread,
                        flagged=is_flagged,
                        has_attachments=bool(item.get("hasAttachments")),
                        categories=list(item.get("categories") or []),
                        internet_msg_id=item.get("internetMessageId"),
                    )
                )
            results.sort(key=lambda m: m.received_at or "", reverse=True)
            return results[:top]

    async def fetch_message(
        self,
        *,
        message_ref: str,
        max_body_chars: int = 8000,
    ) -> LiveMessageDetail:
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token, text_body=True)
        sel = (
            "id,internetMessageId,subject,from,replyTo,toRecipients,ccRecipients,"
            "receivedDateTime,body,internetMessageHeaders,webLink,hasAttachments,"
            "isRead,flag,categories,parentFolderId"
        )
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            msg_url = f"{GRAPH_BASE_URL}/me/messages/{quote(message_ref, safe='')}?$select={sel}"
            resp = await client.get(msg_url, headers=headers)
            if resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph fetch_message failed (HTTP {resp.status_code}): {resp.text[:300]}"
                )
            item = resp.json()
            body_obj = item.get("body") or {}
            ctype = (body_obj.get("contentType") or "text").lower()
            raw_content = body_obj.get("content") or ""
            full_clean = clean_and_truncate(raw_content, is_html=(ctype == "html"), max_chars=0)
            truncated = max_body_chars > 0 and len(full_clean) > max_body_chars
            body_text = full_clean[: max(0, max_body_chars - 1)].rstrip() + "…" if truncated else full_clean

            attachments: list[dict[str, Any]] = []
            if item.get("hasAttachments"):
                a_url = (
                    f"{GRAPH_BASE_URL}/me/messages/{quote(message_ref, safe='')}/attachments"
                    "?$select=id,name,contentType,size,isInline"
                )
                a_resp = await client.get(a_url, headers=self._headers(access_token))
                if a_resp.status_code < 400:
                    idx = 0
                    for att in a_resp.json().get("value") or []:
                        if att.get("isInline"):
                            continue
                        attachments.append(
                            {
                                "index": idx,
                                "id": str(att.get("id") or ""),
                                "filename": str(att.get("name") or "attachment"),
                                "content_type": str(att.get("contentType") or "application/octet-stream").lower(),
                                "size_bytes": int(att.get("size") or 0),
                            }
                        )
                        idx += 1

            is_bulk, _unsub, in_reply_to, references = _extract_graph_headers(item)
            imsg_id = item.get("internetMessageId")
            sender_str = _format_sender(item)
            sender_addr, _ = parse_sender_identity(
                ((item.get("from") or {}).get("emailAddress") or {}).get("address") or sender_str
            )
            flag_obj = item.get("flag") or {}
            raw_link = str(item.get("webLink") or "").strip()
            return LiveMessageDetail(
                message_ref=str(item.get("id") or message_ref),
                folder=str(item.get("parentFolderId") or ""),
                sender=sender_str,
                sender_email=sender_addr,
                reply_to=_extract_reply_to(item),
                to_addresses=_format_recipients(item.get("toRecipients")),
                cc_addresses=_format_recipients(item.get("ccRecipients")),
                subject=(item.get("subject") or "").strip() or "(no subject)",
                body_text=body_text,
                received_at=item.get("receivedDateTime"),
                internet_msg_id=imsg_id,
                in_reply_to=in_reply_to,
                references=references,
                thread_root_id=extract_thread_root_id(imsg_id, in_reply_to, references),
                unread=not bool(item.get("isRead")),
                flagged=(str(flag_obj.get("flagStatus") or "").lower() == "flagged"),
                has_attachments=bool(attachments or item.get("hasAttachments")),
                attachments=attachments,
                categories=list(item.get("categories") or []),
                web_link=raw_link if raw_link.lower().startswith("https://") else None,
                is_bulk=is_bulk,
                body_truncated=truncated,
            )

    async def fetch_attachment(
        self,
        *,
        message_ref: str,
        index: int,
    ) -> AttachmentPayload:
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            url = f"{GRAPH_BASE_URL}/me/messages/{quote(message_ref, safe='')}/attachments"
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:
                raise MailProviderError(f"Microsoft Graph attachment list failed (HTTP {resp.status_code}).")
            non_inline = [a for a in (resp.json().get("value") or []) if not a.get("isInline")]
            if index < 0 or index >= len(non_inline):
                raise MailProviderError(f"Attachment index {index} out of range.")
            att = non_inline[index]
            raw_b64 = att.get("contentBytes")
            if not isinstance(raw_b64, str):
                raise MailProviderError("Attachment does not contain binary file bytes.")
            return AttachmentPayload(
                index=index,
                filename=str(att.get("name") or "attachment"),
                content_type=str(att.get("contentType") or "application/octet-stream").lower(),
                data=base64.b64decode(raw_b64),
            )

    async def apply_labels(
        self,
        *,
        message_ref: str,
        add_labels: list[str] | None = None,
        remove_labels: list[str] | None = None,
        flag: bool | None = None,
        mark_read: bool | None = None,
    ) -> dict[str, Any]:
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = self._headers(access_token, json_body=True)
        add_list = [x.strip() for x in (add_labels or []) if x.strip()]
        rm_set = {x.strip().lower() for x in (remove_labels or []) if x.strip()}
        patch_payload: dict[str, Any] = {}
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            msg_url = f"{GRAPH_BASE_URL}/me/messages/{quote(message_ref, safe='')}"
            if add_list or rm_set:
                get_resp = await client.get(f"{msg_url}?$select=categories", headers=headers)
                if get_resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph read categories failed (HTTP {get_resp.status_code}): {get_resp.text[:300]}"
                    )
                current = list(get_resp.json().get("categories") or [])
                merged = [c for c in current if str(c).strip().lower() not in rm_set]
                existing_low = {str(c).strip().lower() for c in merged}
                for label in add_list:
                    if label.lower() not in existing_low:
                        merged.append(label)
                        existing_low.add(label.lower())
                patch_payload["categories"] = merged
            if mark_read is not None:
                patch_payload["isRead"] = bool(mark_read)
            if flag is not None:
                patch_payload["flag"] = {"flagStatus": "flagged" if flag else "notFlagged"}
            if patch_payload:
                p_resp = await client.patch(msg_url, headers=headers, json=patch_payload)
                if p_resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph apply_labels PATCH failed (HTTP {p_resp.status_code}): {p_resp.text[:300]}"
                    )
        return {
            "message_ref": message_ref,
            "categories": patch_payload.get("categories"),
            "flag": flag,
            "mark_read": mark_read,
        }

    async def file_message(
        self,
        *,
        message_ref: str,
        destination_folder: str,
        mark_read: bool | None = None,
    ) -> dict[str, Any]:
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = self._headers(access_token, json_body=True)
        dest = (destination_folder or "").strip()
        if not dest:
            raise MailProviderError("destination_folder is required.")
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            msg_url = f"{GRAPH_BASE_URL}/me/messages/{quote(message_ref, safe='')}"
            if mark_read is not None:
                p_resp = await client.patch(msg_url, headers=headers, json={"isRead": bool(mark_read)})
                if p_resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph mark_read PATCH failed (HTTP {p_resp.status_code}): {p_resp.text[:300]}"
                    )
            dest_id = await self._resolve_folder_path(client, headers, dest, create=True)
            if not dest_id:
                raise MailProviderError(f"Could not resolve destination folder {dest!r}.")
            m_resp = await client.post(f"{msg_url}/move", headers=headers, json={"destinationId": dest_id})
            if m_resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph move failed (HTTP {m_resp.status_code}): {m_resp.text[:300]}"
                )
            new_id = str(m_resp.json().get("id") or message_ref)
            return {
                "message_ref": new_id,
                "destination_folder": dest,
                "mark_read": mark_read,
            }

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
        """Create or update a Graph draft (brand-new OR Mail-style quoted threaded reply)."""
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = self._headers(access_token, json_body=True)
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            final_to = (to or "").strip()
            final_cc = (cc or "").strip() or None
            final_subject = (subject or "").strip()
            final_body = body_text or ""

            if reply_to_ref:
                orig_url = (
                    f"{GRAPH_BASE_URL}/me/messages/{quote(reply_to_ref, safe='')}"
                    "?$select=id,subject,from,replyTo,receivedDateTime,body"
                )
                o_resp = await client.get(orig_url, headers=self._headers(access_token, text_body=True))
                if o_resp.status_code < 400:
                    orig = o_resp.json()
                    orig_sender = _format_sender(orig)
                    orig_reply_to = _extract_reply_to(orig)
                    orig_subject = (orig.get("subject") or "").strip() or "(no subject)"
                    orig_date = orig.get("receivedDateTime")
                    orig_body_obj = orig.get("body") or {}
                    orig_raw = orig_body_obj.get("content") or ""
                    orig_clean = clean_and_truncate(
                        orig_raw,
                        is_html=((orig_body_obj.get("contentType") or "text").lower() == "html"),
                        max_chars=12_000,
                    )
                    if not final_to:
                        final_to = orig_reply_to or orig_sender
                    if not final_subject:
                        final_subject = (
                            orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
                        )
                    final_body = format_quoted_reply(
                        final_body,
                        original_body=orig_clean,
                        original_sender=orig_sender,
                        original_date=orig_date,
                    )

            patch_payload: dict[str, Any] = {
                "subject": final_subject or "(no subject)",
                "body": {"contentType": "Text", "content": final_body},
            }
            to_entries = _recipient_entries(final_to)
            if to_entries:
                patch_payload["toRecipients"] = to_entries
            cc_entries = _recipient_entries(final_cc)
            if cc_entries:
                patch_payload["ccRecipients"] = cc_entries

            if existing_draft_ref:
                existing_url = f"{GRAPH_BASE_URL}/me/messages/{quote(existing_draft_ref, safe='')}"
                u_resp = await client.patch(existing_url, headers=headers, json=patch_payload)
                if u_resp.status_code < 400:
                    return {
                        "draft_ref": existing_draft_ref,
                        "to": final_to,
                        "subject": patch_payload["subject"],
                        "threaded": bool(reply_to_ref),
                    }
                if u_resp.status_code != 404:
                    raise MailProviderError(
                        f"Microsoft Graph draft PATCH failed (HTTP {u_resp.status_code}): {u_resp.text[:300]}"
                    )

            if reply_to_ref:
                r_resp = await client.post(
                    f"{GRAPH_BASE_URL}/me/messages/{quote(reply_to_ref, safe='')}/createReply",
                    headers=headers,
                    json={},
                )
                if r_resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph createReply failed (HTTP {r_resp.status_code}): {r_resp.text[:300]}"
                    )
                draft_id = str(r_resp.json().get("id") or "")
                if not draft_id:
                    raise MailProviderError("Microsoft Graph createReply returned empty draft id.")
                p_resp = await client.patch(
                    f"{GRAPH_BASE_URL}/me/messages/{quote(draft_id, safe='')}",
                    headers=headers,
                    json=patch_payload,
                )
                if p_resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph draft PATCH failed (HTTP {p_resp.status_code}): {p_resp.text[:300]}"
                    )
                return {
                    "draft_ref": draft_id,
                    "to": final_to,
                    "subject": patch_payload["subject"],
                    "threaded": True,
                }

            # Brand-new draft via POST /me/messages
            c_resp = await client.post(f"{GRAPH_BASE_URL}/me/messages", headers=headers, json=patch_payload)
            if c_resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph create draft failed (HTTP {c_resp.status_code}): {c_resp.text[:300]}"
                )
            draft_id = str(c_resp.json().get("id") or "")
            return {
                "draft_ref": draft_id,
                "to": final_to,
                "subject": patch_payload["subject"],
                "threaded": False,
            }

    # --- Layer 2 Helpers: Sent Contacts & Draft Drop-Box ---

    async def fetch_sent_contacts(self, *, limit: int = 200) -> list[SentContactEntry]:
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        self_low = self.email_address.strip().lower()
        entries: list[SentContactEntry] = []
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            url = (
                f"{GRAPH_BASE_URL}/me/mailFolders/sentitems/messages"
                f"?$top={max(1, min(int(limit), 100))}"
                "&$select=toRecipients,ccRecipients,sentDateTime,internetMessageId"
                "&$orderby=sentDateTime desc"
            )
            fetched = 0
            next_url: str | None = url
            while next_url and fetched < limit:
                resp = await client.get(next_url, headers=headers)
                if resp.status_code >= 400:
                    logger.warning("Graph fetch_sent_contacts failed (HTTP %d)", resp.status_code)
                    break
                data = resp.json()
                for item in data.get("value") or []:
                    fetched += 1
                    sent_at = item.get("sentDateTime")
                    imsg = normalize_msgid(item.get("internetMessageId"))
                    added_for_msg = False
                    for group_key in ("toRecipients", "ccRecipients"):
                        for rcpt in item.get(group_key) or []:
                            e_obj = (rcpt or {}).get("emailAddress") or {}
                            addr = str(e_obj.get("address") or "").strip().lower()
                            name = str(e_obj.get("name") or "").strip() or None
                            if not addr or "@" not in addr or addr == self_low:
                                continue
                            entries.append(
                                SentContactEntry(
                                    email=addr,
                                    display_name=name,
                                    sent_at=sent_at,
                                    internet_msg_id=imsg if not added_for_msg else None,
                                )
                            )
                            added_for_msg = True
                    if not added_for_msg and imsg:
                        entries.append(SentContactEntry(email="", sent_at=sent_at, internet_msg_id=imsg))
                    if fetched >= limit:
                        break
                next_url = data.get("@odata.nextLink")
        return entries

    @staticmethod
    def _raw_message_from_graph_item(item: dict[str, Any], *, max_body_chars: int) -> RawMessage | None:
        msg_id = str(item.get("id") or "")
        if not msg_id:
            return None
        body_obj = item.get("body") or {}
        ctype = (body_obj.get("contentType") or "text").lower()
        raw_content = body_obj.get("content") or item.get("bodyPreview") or ""
        body_text = clean_and_truncate(raw_content, is_html=(ctype == "html"), max_chars=max_body_chars)
        snippet = (item.get("bodyPreview") or "").strip() or make_snippet(body_text)
        formatted_sender = _format_sender(item)
        raw_addr = ((item.get("from") or {}).get("emailAddress") or {}).get("address") or ""
        sender_email, sender_domain = parse_sender_identity(raw_addr or formatted_sender)
        is_bulk, unsubscribe_url, in_reply_to, references = _extract_graph_headers(item)
        imsg_id = item.get("internetMessageId")
        raw_web_link = str(item.get("webLink") or "").strip()
        return RawMessage(
            external_id=msg_id,
            internet_msg_id=imsg_id,
            in_reply_to=in_reply_to,
            references=references,
            thread_root_id=extract_thread_root_id(imsg_id, in_reply_to, references),
            sender=formatted_sender,
            sender_email=sender_email,
            sender_domain=sender_domain,
            reply_to=_extract_reply_to(item),
            to_addresses=_format_recipients(item.get("toRecipients")),
            cc_addresses=_format_recipients(item.get("ccRecipients")),
            web_link=raw_web_link if raw_web_link.lower().startswith("https://") else None,
            has_attachments=bool(item.get("hasAttachments")),
            is_bulk=is_bulk,
            unsubscribe_url=unsubscribe_url,
            subject=(item.get("subject") or "").strip() or "(no subject)",
            body_text=body_text,
            received_at=item.get("receivedDateTime"),
            snippet=make_snippet(snippet),
        )

    async def list_inbox_ids_since(self, *, since: datetime) -> list[str]:
        """List all INBOX ImmutableIds received on/after `since` without touching delta cursors.

        Snapshots the full ID list up front so moving messages out of INBOX during
        `mail.backfill_sweep` can never cause Graph `$skip` pagination to skip emails.
        """
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        since_iso = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        flt = quote(f"receivedDateTime ge {since_iso}", safe="")
        next_url: str | None = (
            f"{GRAPH_BASE_URL}/me/mailFolders/inbox/messages"
            f"?$filter={flt}&$select=id&$orderby=receivedDateTime desc&$top=100"
        )
        seen: set[str] = set()
        ids: list[str] = []
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            while next_url:
                resp = await client.get(next_url, headers=headers)
                if resp.status_code >= 400:
                    raise MailProviderError(
                        f"Microsoft Graph backfill ID list failed (HTTP {resp.status_code}): {resp.text[:300]}"
                    )
                data = resp.json()
                for item in data.get("value") or []:
                    mid = str(item.get("id") or "")
                    if mid and mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
                next_url = data.get("@odata.nextLink")
        return ids

    async def fetch_inbox_messages_by_ids(
        self,
        *,
        ids: list[str],
        max_body_chars: int = 1500,
    ) -> list[RawMessage]:
        """Fetch messages by ImmutableId using Graph `$batch` (max 20/call) with 429 retry."""
        if not ids:
            return []
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token, json_body=True)
        sel = (
            "id,internetMessageId,subject,from,replyTo,toRecipients,ccRecipients,"
            "receivedDateTime,bodyPreview,body,internetMessageHeaders,webLink,hasAttachments"
        )
        sub_headers = {
            "Prefer": f'{IMMUTABLE_ID_PREFER}, outlook.body-content-type="text"',
            "Accept": "application/json",
        }
        messages_by_id: dict[str, RawMessage] = {}
        async with httpx.AsyncClient(timeout=45.0, transport=self._transport) as client:
            for start in range(0, len(ids), 20):
                chunk = ids[start : start + 20]
                pending = list(chunk)
                for attempt in range(2):
                    if not pending:
                        break
                    reqs = [
                        {
                            "id": str(idx),
                            "method": "GET",
                            "url": f"/me/messages/{quote(mid, safe='')}?$select={sel}",
                            "headers": sub_headers,
                        }
                        for idx, mid in enumerate(pending)
                    ]
                    resp = await client.post(
                        f"{GRAPH_BASE_URL}/$batch",
                        headers=headers,
                        json={"requests": reqs},
                    )
                    if resp.status_code == 429 and attempt == 0:
                        wait_s = min(max(float(resp.headers.get("Retry-After") or "2"), 1.0), 10.0)
                        await asyncio.sleep(wait_s)
                        continue
                    if resp.status_code >= 400:
                        raise MailProviderError(
                            f"Microsoft Graph backfill $batch failed (HTTP {resp.status_code}): {resp.text[:300]}"
                        )
                    retry_ids: list[str] = []
                    retry_wait = 0.0
                    for sub in resp.json().get("responses") or []:
                        raw_idx = sub.get("id")
                        try:
                            mid = pending[int(raw_idx)]
                        except (TypeError, ValueError, IndexError):
                            continue
                        status = int(sub.get("status") or 0)
                        if status == 200:
                            parsed = self._raw_message_from_graph_item(
                                sub.get("body") or {},
                                max_body_chars=max_body_chars,
                            )
                            if parsed is not None:
                                messages_by_id[mid] = parsed
                        elif status in (429, 503, 504) and attempt == 0:
                            retry_ids.append(mid)
                            ra = (sub.get("headers") or {}).get("Retry-After") or (sub.get("headers") or {}).get("retry-after")
                            try:
                                retry_wait = max(retry_wait, float(ra))
                            except (TypeError, ValueError):
                                retry_wait = max(retry_wait, 2.0)
                        elif status == 404:
                            continue
                        elif status >= 400:
                            raise MailProviderError(
                                f"Microsoft Graph backfill message fetch failed (HTTP {status})"
                            )
                    pending = retry_ids
                    if pending and attempt == 0:
                        await asyncio.sleep(min(max(retry_wait, 1.0), 10.0))
        return [messages_by_id[mid] for mid in ids if mid in messages_by_id]

    async def list_inbox_page_since(
        self,
        *,
        since: datetime,
        page_size: int = 25,
        max_body_chars: int = 1500,
        next_url: str | None = None,
    ) -> tuple[list[RawMessage], str | None, int | None]:
        """Paginated non-delta INBOX listing for `mail.backfill_sweep` (never touches delta cursors)."""
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token, text_body=True)
        total_estimate: int | None = None
        since_iso = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            if next_url is None:
                flt = quote(f"receivedDateTime ge {since_iso}", safe="")
                c_resp = await client.get(
                    f"{GRAPH_BASE_URL}/me/mailFolders/inbox/messages?$top=1&$count=true&$filter={flt}&$select=id",
                    headers={**self._headers(access_token), "ConsistencyLevel": "eventual"},
                )
                if c_resp.status_code == 200:
                    raw_count = c_resp.json().get("@odata.count")
                    if isinstance(raw_count, int):
                        total_estimate = raw_count
                sel = (
                    "id,internetMessageId,subject,from,replyTo,toRecipients,ccRecipients,"
                    "receivedDateTime,bodyPreview,body,internetMessageHeaders,webLink,hasAttachments"
                )
                target_url = (
                    f"{GRAPH_BASE_URL}/me/mailFolders/inbox/messages"
                    f"?$filter={flt}"
                    f"&$select={sel}&$orderby=receivedDateTime desc&$top={max(1, min(int(page_size), 50))}"
                )
            else:
                target_url = next_url

            resp = await client.get(target_url, headers=headers)
            if resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph backfill list failed (HTTP {resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json()
            messages: list[RawMessage] = []
            for item in data.get("value") or []:
                parsed = self._raw_message_from_graph_item(item, max_body_chars=max_body_chars)
                if parsed is not None:
                    messages.append(parsed)
            return messages, data.get("@odata.nextLink"), total_estimate

    async def list_draft_trigger_messages(self, *, folder: str = "Atrium/Draft") -> list[DraftTriggerMessage]:
        access_token = await self._acquire_access_token()
        headers = self._headers(access_token)
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            fid = await self._resolve_folder_path(client, headers, folder, create=False)
            if not fid:
                return []
            url = (
                f"{GRAPH_BASE_URL}/me/mailFolders/{quote(fid, safe='')}/messages"
                "?$top=20&$select=id,internetMessageId,from,subject"
            )
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:
                return []
            triggers: list[DraftTriggerMessage] = []
            for item in resp.json().get("value") or []:
                mid = str(item.get("id") or "")
                if not mid:
                    continue
                triggers.append(
                    DraftTriggerMessage(
                        message_ref=mid,
                        folder=folder,
                        external_id=mid,
                        internet_msg_id=item.get("internetMessageId"),
                        sender=_format_sender(item),
                        subject=(item.get("subject") or "").strip(),
                    )
                )
            return triggers
