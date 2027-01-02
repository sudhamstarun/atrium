# Atrium

Private, local-first personal AI backend running on macOS (Python 3.13 via `uv`, FastAPI, SQLite WAL, Ollama MLX).

## Architecture

- **1Password-backed secrets (`op` CLI):** Dedicated least-privilege **`Atrium`** vault with optional `OP_SERVICE_ACCOUNT_TOKEN` for unattended 24/7 operation. SQLite stores only `op://Atrium/...` references.
- **Multi-User Passkeys, Sessions & Scoped PATs:** Invite-only WebAuthn Passkeys, HttpOnly session cookies, CSRF protection, SHA-256 hashed scoped Personal Access Tokens, and row-level `user_id` tenancy.
- **Dual Front Doors (MCP + REST):** One `ModuleRegistry` exposed over `/v1/*` REST and `/mcp` Streamable HTTP (plus `atrium mcp` stdio bridge), all protected by session or Bearer authentication.
- **Tool Execution, Audit & Approval Firewall:** `read_only=True` executes and writes to `audit_log`; `read_only=False` queues a `pending` approval and executes the registered tool only after explicit user approval via `POST /v1/approvals/{id}/approve`.
- **Job Engine + Fast-Model Lane:** `/v1/jobs` with per-user single-flight overlap guard (`409 Conflict`) and `JobContext.complete_json()` pinned to `Priority.LOW`, `ATRIUM_FAST_MODEL="gemma4:e4b"`, `think=False`, `temperature=0.0`.
- **Installable Ops-Only Control-Plane PWA (`/ui`):** Catppuccin Mocha/Latte zero-CDN web app for **Mail Ops** (Connected Accounts & Outlook RW upgrade, Autopilot status & Run/Backfill controls, Rules manager with `manual`/`mailbox_move` badges, Personal Reply Style Guide, Recent Autopilot Log), Jobs, Approvals/Audit, and Chat.
- **Pillar #1 — Phase 6 Reusable Live Mailbox Primitives & Invisible Inbox Butler:**
  - **Layer 1 (11 Option-1 MCP + REST Tools):** Live Read (`mail.list_accounts`, `mail.list_folders`, `mail.find_messages`, `mail.fetch_message`, `mail.fetch_attachment`), Safe Reversible Write — direct + audited (`mail.apply_labels`, `mail.file_message`, `mail.compose_draft`), and Autopilot Controls (`mail.list_rules`, `mail.set_rule`, `mail.run_autopilot`). Works over the full live mailbox (IMAP `<uidvalidity>:<uid>:<folder>` + Graph `Prefer: IdType="ImmutableId"`), never a 7-day mirror.
  - **Layer 2 (`mail.autopilot` + `mail.draft_watcher`):** Keeps Apple Mail & Outlook Android spotless — only `Atrium/Attention` (Red; Flagged if urgency ≥ 4) and active 15m `Atrium/Security` OTPs stay in `INBOX`; `Finance` (Green), `Deliveries` (Blue), `Jobs` (Teal), `Reading` (Purple) archive unread; `Noise` (Gray) archives read.
  - **3-Tier Classification Funnel:** Tier 0 (`mail_rules` + Sent-mail `mail_contacts` graph) → Tier 1 fast model (`ATRIUM_FAST_MODEL`) → Tier 2 smart-model escalation (`ATRIUM_MODEL` / `ATRIUM_DRAFT_MODEL`) on low confidence (`< 0.85`), contact/urgency conflicts, or `needs_reply == true`.
  - **Conservative Auto-Drafting + `Atrium/Draft` Drop-Box:** Max 1 threaded, Mail-style quoted draft/thread on clear human questions, plus 2-minute `mail.draft_watcher` polling `Atrium/Draft` (drafts reply → moves email back to `INBOX`).
  - **Zero-UI Move Learning:** Dragging mis-sorted mail into another `Atrium/*` folder in Apple Mail or Outlook Android auto-learns a `sender_email` rule (`source="mailbox_move"`, excluding `security_otp`).
  - **Hardened Attachment Extractor:** Magic-byte sniffing, PDF subprocess (`20s` / `64 MB`), Office XML (`20 MB` cap), paginated text/ICS/CSV/HTML/EML, and image resize/bomb guard (`<= 1568 px` / `<= 3 MB`).
  - **Zero send / permanent-delete capability:** No `smtplib`, no `Mail.Send`, no Graph HTTP `DELETE`.
- **Pillar #2 — Provider-Agnostic Tasks Module (`TickTick Open API v1`):**
  - **SQLite Sync Cache (`tasks.sync`):** Syncs connected task accounts every 5 minutes so `GET /v1/tasks/today` answers quickly without rate-limit pressure.
  - **Dual Front Doors (MCP + REST):** Exposes `tasks.list_projects`, `tasks.list_today`, `tasks.find_tasks`, and reversible `safe_write` tools (`tasks.create_task`, `tasks.update_task`, `tasks.complete_task`, `tasks.sync`) plus MCP resource `atrium://tasks/today`.
  - **Least-Privilege Auth & Safety:** Separate `tasks:read` and `tasks:write` PAT scopes, 1Password storage (`op://Atrium/Tasks - <label>/token`), and zero permanent-delete tools.

## Quick Start

```bash
uv sync
uv run pytest -v
```

### 1. 1Password Setup (Recommended)

1. Install the 1Password CLI:
   ```bash
   brew install --cask 1password-cli
   ```
2. Create a dedicated vault named **`Atrium`** in 1Password.
3. For unattended 24/7 operation (no Touch ID popups), create a **1Password Service Account** scoped *only* to the **`Atrium`** vault with **read + write** permissions (write is needed so rotating Outlook/M365 MSAL token caches persist automatically) and export `OP_SERVICE_ACCOUNT_TOKEN`.
4. Generate and store Atrium's Bearer token:
   ```bash
   uv run atrium token
   ```
   Canonical vault paths:
   - `op://Atrium/Atrium API/token`
   - `op://Atrium/Microsoft Entra/client_id`
   - `op://Atrium/Mail - <label>/password`
   - `op://Atrium/Mail - <label>/msal_cache`

### 2. Pull Fast Triage Model

```bash
ollama pull gemma4:e4b
```

Override with `ATRIUM_FAST_MODEL` if desired (e.g. `qwen3.5:4b` or `gemma4:e2b`).

### 3. Connect Mail Accounts

Accounts can be added directly from the PWA (**Inbox → Accounts**) or via the CLI (all commands accept an optional `--user <email|slug>` flag for multi-user setups):

#### Gmail / IMAP (App Password)
```bash
uv run atrium mail add-gmail --label gmail --email you@gmail.com
```

#### Outlook.com / Microsoft 365 (Microsoft Entra Public Client App)
1. Register a free **Public Client App** in Microsoft Entra ID:
   - Supported account types: **Accounts in any organizational directory and personal Microsoft accounts**.
   - Authentication → **Allow public client flows: Yes** (enables Device Code Flow).
   - API permissions → Microsoft Graph → Delegated → **`Mail.Read`** (plus optional **`Mail.ReadWrite`** if you opt into filing & drafts; never add `Mail.Send`).
2. Save the Application (client) ID in 1Password at `op://Atrium/Microsoft Entra/client_id`.
3. Authorize via Device Code Flow (read-only by default):
   ```bash
   uv run atrium mail add-outlook --label outlook --email you@outlook.com --tenant consumers
   ```
   *(For work/school M365, use `--tenant organizations` or your tenant ID. If the org requires IT admin consent for `Mail.Read`, Atrium surfaces the `AADSTS65001` error on that account only without disrupting other accounts.)*
4. Optional: opt into filing & Drafts folder support for Outlook:
   ```bash
   uv run atrium mail upgrade-outlook --label outlook
   ```

#### Sync & Manage
```bash
uv run atrium mail list
uv run atrium mail sync
uv run atrium mail remove <label>
```

### 4. Connect Task Accounts (TickTick)

```bash
# Personal API Token (TickTick Web -> Settings -> Account -> API Token)
uv run atrium tasks add-ticktick --label ticktick --timezone Asia/Hong_Kong

# Or OAuth 2.0 loopback flow (developer.ticktick.com/manage)
uv run atrium tasks add-ticktick --label ticktick --timezone Asia/Hong_Kong --oauth

uv run atrium tasks list
uv run atrium tasks sync
uv run atrium tasks remove ticktick
```

## Connecting AI Agents via MCP

### Local Stdio Bridge (`pi`, Claude Desktop, Cursor, Antigravity)
```json
{
  "mcpServers": {
    "atrium": {
      "command": "uv",
      "args": ["--directory", "/path/to/atrium", "run", "atrium", "mcp"]
    }
  }
}
```

### Remote Streamable HTTP (over Tailscale Serve)
- Endpoint: `https://<your-tailscale-host>/mcp` (or `http://127.0.0.1:8000/mcp` locally)
- Header: `Authorization: Bearer <token from op://Atrium/Atrium API/token>`

```json
{
  "mcpServers": {
    "atrium": {
      "url": "https://<your-tailscale-host>/mcp",
      "headers": {
        "Authorization": "Bearer ${ATRIUM_API_TOKEN}"
      }
    }
  }
}
```

## REST Endpoints

- `GET /health` (public minimal liveness; full diagnostics with Bearer token)
- `POST /v1/chat`, `GET/DELETE /v1/conversations`
- `GET /v1/tools`
- `GET /v1/approvals`, `POST /v1/approvals/{id}/approve`, `POST /v1/approvals/{id}/reject`
- `GET /v1/audit?module=&actor=&limit=100`
- `GET /v1/jobs`, `GET /v1/jobs/runs`, `GET /v1/jobs/runs/{job_id}`, `POST /v1/jobs/{full_name}/run`
- `GET /v1/mail/summary`, `GET /v1/mail/items?sort=urgency|newest&offset=0&limit=50`, `GET /v1/mail/items/{id}`
- `POST /v1/mail/items/{id}/category`, `POST /v1/mail/items/{id}/dismiss`, `POST /v1/mail/items/{id}/restore`, `POST /v1/mail/items/{id}/retriage`, `POST /v1/mail/items/bulk-dismiss`
- `POST /v1/mail/filing/backfill`
- `GET/POST /v1/mail/rules`, `PATCH/DELETE /v1/mail/rules/{id}`, `GET /v1/mail/senders`
- `POST /v1/mail/items/{id}/draft`, `GET /v1/mail/drafts`, `PATCH/DELETE /v1/mail/drafts/{id}`, `POST /v1/mail/drafts/{id}/push`
- `GET/PUT /v1/mail/style`
- `GET /v1/mail/autopilot/status`, `POST /v1/mail/autopilot/run`
- `GET /v1/mail/accounts/{label}/folders`, `POST /v1/mail/accounts/{label}/messages/search`, `GET /v1/mail/accounts/{label}/messages/{ref}`
- `GET /v1/mail/accounts/{label}/messages/{ref}/attachments/{index}`, `POST /v1/mail/accounts/{label}/messages/{ref}/labels`, `POST /v1/mail/accounts/{label}/messages/{ref}/file`, `POST /v1/mail/accounts/{label}/drafts`
- `GET /v1/mail/accounts`, `POST /v1/mail/accounts/gmail`, `PATCH/DELETE /v1/mail/accounts/{id}`, `POST /v1/mail/accounts/outlook/device-flow/start`, `GET /v1/mail/accounts/outlook/device-flow/{flow_id}`, `POST /v1/mail/sync`
- `GET /v1/tasks/today`, `GET /v1/tasks/items`, `GET /v1/tasks/projects`, `GET /v1/tasks/accounts`, `POST /v1/tasks/sync`, `POST /v1/tasks/items`, `PATCH /v1/tasks/items/{id}`, `POST /v1/tasks/items/{id}/complete`

## Mac Studio 24/7 Migration Checklist

1. Copy `data/atrium.db` and `.env` to the Mac Studio.
2. Ensure `OP_SERVICE_ACCOUNT_TOKEN` is set (least-privilege `Atrium` vault with read+write for MSAL cache rotation).
3. Update `.env` for the Mac Studio host (`ATRIUM_WEBAUTHN_RP_ID`, `ATRIUM_WEBAUTHN_ORIGINS`, and larger local models if desired in `ATRIUM_FAST_MODEL`, `ATRIUM_MODEL`, `ATRIUM_DRAFT_MODEL`).
4. Install and load `deploy/com.atrium.api.plist.template` + `tailscale serve`.
5. Bounded SQLite retention (`ATRIUM_MAIL_BODY_RETENTION_DAYS=30`, `ATRIUM_AUDIT_RETENTION_DAYS=90`) runs automatically at the end of every `mail.autopilot` cycle.

## MCP Resources

- `atrium://system/status`
- `atrium://jobs/recent`
- `atrium://mail/digest`
- `atrium://tasks/today`
