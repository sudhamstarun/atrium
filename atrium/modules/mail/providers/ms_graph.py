"""Strictly read-only Microsoft Graph mail provider (Outlook.com & Outlook 365).

Uses `msal.PublicClientApplication` with `SerializableTokenCache` persisted in
1Password via `SecretStore`. Requests strictly the read-only `Mail.Read` scope
(MSAL handles refresh tokens automatically without passing reserved scopes).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx
import msal

from atrium.core.secrets import SecretStore, SecretStoreError
from atrium.modules.mail.providers.base import (
    DraftResult,
    FetchResult,
    FilingAction,
    FilingResult,
    MailProviderError,
    RawMessage,
    clean_and_truncate,
    detect_bulk_headers,
    extract_https_unsubscribe,
    make_snippet,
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


async def run_device_code_flow(
    *,
    client_id: str,
    tenant: str,
    label: str,
    secret_store: SecretStore,
    scopes: list[str] | None = None,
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

    item_title = f"Mail - {label}"
    secret_ref = await secret_store.put(
        item_title,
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
) -> tuple[str, dict[str, Any]]:
    """Opt-in Device Code re-auth requesting `Mail.ReadWrite` for filing/drafts (never sends)."""
    return await run_device_code_flow(
        client_id=client_id,
        tenant=tenant,
        label=label,
        secret_store=secret_store,
        scopes=GRAPH_FILING_SCOPES,
    )


def _format_sender(msg: dict[str, Any]) -> str:
    sender_obj = (msg.get("from") or {}).get("emailAddress") or {}
    name = (sender_obj.get("name") or "").strip()
    address = (sender_obj.get("address") or "").strip()
    if name and address:
        return f"{name} <{address}>"
    return address or name or "(unknown sender)"


def _extract_graph_headers(msg: dict[str, Any]) -> tuple[bool, str | None]:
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
    return is_bulk, extract_https_unsubscribe(list_unsub)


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
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.label = label
        self.email_address = email_address
        self.secret_ref = secret_ref
        self.client_id_ref = client_id_ref
        self.secret_store = secret_store
        self.tenant = tenant
        self.graph_scope_mode = graph_scope_mode
        self._transport = transport

    async def _acquire_access_token(self, scopes: list[str] | None = None) -> str:
        requested_scopes = list(scopes or GRAPH_READ_ONLY_SCOPES)
        try:
            client_id = await self.secret_store.get(self.client_id_ref)
            raw_cache = await self.secret_store.get(self.secret_ref)
        except SecretStoreError as exc:
            raise MailProviderError(f"Failed to read Microsoft credentials from SecretStore: {exc}") from exc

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
        if cache.has_state_changed:
            item_title = f"Mail - {self.label}"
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
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Prefer": 'outlook.body-content-type="text"',
            "Accept": "application/json",
        }

        resume_next_link = cursor.get("next_link")
        delta_link = cursor.get("delta_link")
        if resume_next_link:
            next_url: str | None = str(resume_next_link)
        elif delta_link:
            next_url = str(delta_link)
        else:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            flt = quote(f"receivedDateTime ge {since_iso}", safe="")
            sel = "id,internetMessageId,subject,from,receivedDateTime,bodyPreview,body,internetMessageHeaders"
            next_url = f"{DELTA_ENDPOINT}?$filter={flt}&$select={sel}&$top={min(max_messages, 50)}"

        messages: list[RawMessage] = []
        new_delta_link: str | None = delta_link
        new_next_link: str | None = None
        exhausted_page = False

        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            while next_url and len(messages) < max_messages:
                try:
                    resp = await client.get(next_url, headers=headers)
                except httpx.HTTPError as exc:
                    raise MailProviderError(f"Microsoft Graph request error: {exc}") from exc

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
                for idx, item in enumerate(items):
                    if "@removed" in item:
                        continue
                    msg_id = str(item.get("id") or "")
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
                    is_bulk, unsubscribe_url = _extract_graph_headers(item)
                    messages.append(
                        RawMessage(
                            external_id=msg_id,
                            internet_msg_id=item.get("internetMessageId"),
                            sender=formatted_sender,
                            sender_email=sender_email,
                            sender_domain=sender_domain,
                            is_bulk=is_bulk,
                            unsubscribe_url=unsubscribe_url,
                            subject=(item.get("subject") or "").strip() or "(no subject)",
                            body_text=body_text,
                            received_at=item.get("receivedDateTime"),
                            snippet=make_snippet(snippet),
                        )
                    )
                    if len(messages) >= max_messages:
                        exhausted_page = idx < len(items) - 1
                        break

                if data.get("@odata.nextLink"):
                    next_url = str(data["@odata.nextLink"])
                    if len(messages) >= max_messages:
                        new_next_link = next_url
                else:
                    next_url = None
                    if data.get("@odata.deltaLink") and not exhausted_page:
                        new_delta_link = str(data["@odata.deltaLink"])
                        new_next_link = None
                    elif exhausted_page:
                        # We hit max_messages mid-page; keep previous cursor so the next run
                        # doesn't skip remaining items (already-saved IDs are deduplicated).
                        new_next_link = resume_next_link

        new_cursor: dict[str, Any] = {}
        if new_delta_link:
            new_cursor["delta_link"] = new_delta_link
        if new_next_link:
            new_cursor["next_link"] = new_next_link
        return FetchResult(messages=messages, cursor=new_cursor)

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
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        category_tag = action.folder_name.replace(" - ", ": ")
        patch_payload: dict[str, Any] = {"categories": [category_tag]}
        if action.mark_read:
            patch_payload["isRead"] = True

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

    async def create_draft(
        self,
        *,
        external_id: str,
        to_address: str,
        subject: str,
        body_text: str,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> DraftResult:
        del to_address, in_reply_to, references  # Graph createReply preserves thread recipients
        self._require_write_scope()
        access_token = await self._acquire_access_token(scopes=GRAPH_FILING_SCOPES)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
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
                json={
                    "subject": subject,
                    "body": {"contentType": "Text", "content": body_text},
                },
            )
            if p_resp.status_code >= 400:
                raise MailProviderError(
                    f"Microsoft Graph draft PATCH failed (HTTP {p_resp.status_code}): {p_resp.text[:300]}"
                )
            return DraftResult(provider_draft_id=draft_id)
