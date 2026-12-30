# Atrium — Phase 1 (Shared Baseline)

Private, local-first personal AI home hub running on macOS as a single lightweight FastAPI process backed by local Ollama (`llm-ctl`, native MLX runner) and embedded SQLite.

## Architecture
- **Inference:** Async client over `http://127.0.0.1:11434/v1/chat/completions` (streaming + tool calling) and native `/api/ps`, `/api/tags`, serialized by an in-process `HIGH`/`LOW` `asyncio.PriorityQueue` to respect `OLLAMA_NUM_PARALLEL=1`.
- **Security:** Strictly bound to `127.0.0.1:8000`. Bearer token auth gates all `/v1/*` routes and detailed `/health` diagnostics. Tokens live in macOS Keychain (`keyring`, service `atrium`) with `ATRIUM_API_TOKEN` / `.env` fallback for dev/tests.
- **Registry:** `AtriumModule` contract (`atrium/core/registry.py`) registers optional routers (`/v1/<module>`), OpenAI JSON-schema tools (default `read_only=True`), and background jobs. Reference module: `atrium/modules/system.py`.
- **Storage:** Embedded SQLite at `data/atrium.db` (WAL mode, versioned SQL migrations in `atrium/core/migrations/`).
- **Scheduler:** Embedded async runner dispatching background jobs into the `LOW`-priority GPU lane and recording runs in SQLite `jobs`.

## Quick Start

```bash
# 1. Install dependencies (creates .venv with Python 3.12+)
make sync

# 2. Generate and store a Bearer token in macOS Keychain
make token

# 3. Start the full stack (Ollama via llm-ctl + Atrium on 127.0.0.1:8000 + Tailscale Serve)
atrium up       # or: make up

# Check status or shut everything down cleanly
atrium status   # or: make status
atrium down     # or: make down
```

Optional flags:
- `atrium up --no-tailscale` — local-only mode (skip Tailscale Serve)
- `atrium up --profile balanced` — pass a profile to `llm-ctl on`
- `atrium down --keep-llm` — stop Atrium & Tailscale Serve while leaving Ollama loaded
- `make dev` — foreground auto-reload server for local development

Open `http://127.0.0.1:8000` in a browser (redirects to `/ui`), enter your Bearer token, and test streaming chat + `system` tool calls.

## Running Tests

```bash
make test
```

## API Overview

| Endpoint | Auth | Description |
| :--- | :---: | :--- |
| `GET /health` | Optional | Minimal liveness unauthenticated; adds loaded models, queue depth, and Mac memory/disk when Bearer-authed. |
| `GET /ui` | Public shell | Single-file mobile-friendly SSE smoke-test UI (token stored in `localStorage`). |
| `POST /v1/chat` | Bearer | SSE streaming chat (`delta`, `tool_call`, `tool_result`, `done`, `error`) with multi-turn tool loop and SQLite persistence. |
| `GET /v1/conversations` | Bearer | List saved conversations. |
| `GET /v1/conversations/{id}` | Bearer | Fetch conversation and ordered turns. |
| `DELETE /v1/conversations/{id}` | Bearer | Delete a conversation (cascades messages, writes audit log). |
| `GET /v1/tools` | Bearer | List registered modules and tool schemas. |
| `GET /v1/approvals` | Bearer | List approvals (optional `?status=pending|approved|rejected`). |
| `POST /v1/approvals/{id}/approve` | Bearer | Approve a pending proposal and record audit log entry. |
| `POST /v1/approvals/{id}/reject` | Bearer | Reject a pending proposal and record audit log entry. |

## Private Remote Access via Tailscale Serve

Never bind Atrium or Ollama to `0.0.0.0`. Expose Atrium privately over your tailnet with automatic TLS:

```bash
tailscale serve --bg 8000
tailscale serve status
```

Verify both Ollama and Atrium listen strictly on loopback:

```bash
lsof -nP -iTCP:11434 -sTCP:LISTEN
lsof -nP -iTCP:8000 -sTCP:LISTEN
```

On your Android phone (connected to Tailscale), open `https://<mac>.<tailnet>.ts.net/ui` and paste your Bearer token from `make token-show`.

## Optional macOS LaunchAgent

1. Copy `deploy/com.atrium.api.plist.template` to `~/Library/LaunchAgents/com.atrium.api.plist`.
2. Replace `YOUR_USERNAME` and confirm the path to `uv` (`which uv`).
3. Load it:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.atrium.api.plist
```

Logs are written to `~/Library/Logs/atrium.out.log` and `~/Library/Logs/atrium.err.log`.

## Roadmap (Not Yet Implemented)
- **Phase 2:** Local Docs RAG (Obsidian + PDFs, LanceDB + SQLite FTS5, in-process CPU/CoreML embeddings)
- **Phase 3A:** Personal Finance & Investments (DuckDB ledger, offline deterministic tools)
- **Phase 3B:** Multi-Account Inbox Triage (scheduler, Shadow Mode, approval queue)
- **Phase 3C:** Coding Bridge (`pi` / optional MCP)
- **Phase 4:** Custom Android app (`atrium-android`)
