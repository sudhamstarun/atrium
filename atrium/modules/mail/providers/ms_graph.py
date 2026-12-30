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
    FetchResult,
    MailProviderError,
    RawMessage,
    clean_and_truncate,
    make_snippet,
)

logger = logging.getLogger(__name__)

# HARD GUARDRAIL: strictly read-only scope only.
GRAPH_READ_ONLY_SCOPES: list[str] = ["Mail.Read"]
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
) -> tuple[str, dict[str, Any]]:
    """Interactive OAuth2 Device Code Flow saving the MSAL token cache into 1Password."""
    cache = msal.SerializableTokenCache()
    app = _build_msal_app(client_id=client_id, tenant=tenant, token_cache=cache)

    flow = await asyncio.to_thread(app.initiate_device_flow, scopes=GRAPH_READ_ONLY_SCOPES)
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


def _format_sender(msg: dict[str, Any]) -> str:
    sender_obj = (msg.get("from") or {}).get("emailAddress") or {}
    name = (sender_obj.get("name") or "").strip()
    address = (sender_obj.get("address") or "").strip()
    if name and address:
        return f"{name} <{address}>"
    return address or name or "(unknown sender)"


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
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.label = label
        self.email_address = email_address
        self.secret_ref = secret_ref
        self.client_id_ref = client_id_ref
        self.secret_store = secret_store
        self.tenant = tenant
        self._transport = transport

    async def _acquire_access_token(self) -> str:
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
            scopes=GRAPH_READ_ONLY_SCOPES,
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
            sel = "id,internetMessageId,subject,from,receivedDateTime,bodyPreview,body"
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
                    messages.append(
                        RawMessage(
                            external_id=msg_id,
                            internet_msg_id=item.get("internetMessageId"),
                            sender=_format_sender(item),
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
