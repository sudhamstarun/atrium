# Atrium

Private, local-first personal AI backend running on macOS (Python 3.13 via `uv`, FastAPI, SQLite WAL, Ollama MLX).

## Phase 2 Architecture

- **1Password-backed secrets (`op` CLI):** Dedicated least-privilege **`Atrium`** vault with optional `OP_SERVICE_ACCOUNT_TOKEN` for unattended 24/7 operation. SQLite stores only `op://Atrium/...` references.
- **Dual Front Doors (MCP + REST):** One `ModuleRegistry` exposed over `/v1/*` REST and `/mcp` Streamable HTTP (plus `atrium mcp` stdio bridge), all protected by Bearer authentication.
- **Tool Execution, Audit & Approval Firewall:** `read_only=True` executes and writes to `audit_log`; `read_only=False` queues a `pending` approval instead of mutating live data.
- **Job Engine + Fast-Model Lane:** `/v1/jobs` with single-flight overlap guard (`409 Conflict`) and `JobContext.complete_json()` pinned to `Priority.LOW`, `ATRIUM_FAST_MODEL="gemma4:e4b"`, `think=False`, `temperature=0.0`.
- **Pillar #1 — Strictly Read-Only Mail Sync & Triage:**
  - **Gmail:** stdlib `imaplib.IMAP4_SSL` (`SELECT(..., readonly=True)`), `UIDVALIDITY` + `last_uid` cursor.
  - **Outlook.com & Outlook / Microsoft 365:** `msal` Device Code Flow + `SerializableTokenCache` persisted in 1Password, strictly `Mail.Read` scope, Graph Delta Queries.
  - **Zero write/send capability:** No `smtplib`, no send/write scopes.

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

### 3. Connect Mail Accounts (Strictly Read-Only)

#### Gmail (App Password)
```bash
uv run atrium mail add-gmail --label gmail --email you@gmail.com
```

#### Outlook.com / Microsoft 365 (Microsoft Entra Public Client App)
1. Register a free **Public Client App** in Microsoft Entra ID:
   - Supported account types: **Accounts in any organizational directory and personal Microsoft accounts**.
   - Authentication → **Allow public client flows: Yes** (enables Device Code Flow).
   - API permissions → Microsoft Graph → Delegated → **`Mail.Read`** only.
2. Save the Application (client) ID in 1Password at `op://Atrium/Microsoft Entra/client_id`.
3. Authorize via Device Code Flow:
   ```bash
   uv run atrium mail add-outlook --label outlook --email you@outlook.com --tenant consumers
   ```
   *(For work/school M365, use `--tenant organizations` or your tenant ID. If the org requires IT admin consent for `Mail.Read`, Atrium surfaces the `AADSTS65001` error on that account only without disrupting other accounts.)*

#### Sync & Manage
```bash
uv run atrium mail list
uv run atrium mail sync
uv run atrium mail remove <label>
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
- `GET /v1/mail/summary`, `GET /v1/mail/items`, `GET /v1/mail/items/{id}`, `POST /v1/mail/items/{id}/dismiss`, `POST /v1/mail/items/{id}/restore`, `GET /v1/mail/accounts`, `POST /v1/mail/sync`

## MCP Resources

- `atrium://system/status`
- `atrium://jobs/recent`
- `atrium://mail/digest`
