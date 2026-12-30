"""CLI helpers for Atrium token management, serving, MCP stdio bridge, and mail accounts."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys

import uvicorn

from atrium.config import Settings
from atrium.core.db import Database
from atrium.core.secrets import build_secret_store, format_op_ref
from atrium.core.security import generate_token, load_api_token, store_api_token
from atrium.mcp.stdio_bridge import run_stdio_bridge
from atrium.modules.mail.module import add_mail_account, remove_mail_account
from atrium.modules.mail.providers.ms_graph import (
    run_device_code_flow,
    run_upgrade_device_code_flow,
)
from atrium.ops import get_status, print_status, stack_down, stack_up

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _cmd_token(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)

    if args.show:
        secret = asyncio.run(load_api_token(store, settings))
        if not secret:
            print(
                f"No token found at {settings.op_api_token_ref!r} or ATRIUM_API_TOKEN.",
                file=sys.stderr,
            )
            return 1
        print(secret)
        return 0

    token = args.value or generate_token()
    ref = asyncio.run(store_api_token(store, token))
    print(f"Stored token at {ref}")
    print(f"Token: {token}")
    print("Keep this token private; use it as `Authorization: Bearer <token>`.")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    settings = Settings()
    host = args.host or settings.host
    port = args.port or settings.port

    if host not in LOOPBACK_HOSTS and not settings.allow_non_loopback_bind:
        print(
            f"Refusing to bind Atrium to non-loopback host {host!r}. "
            "Keep Atrium bound to 127.0.0.1 and expose it privately via "
            "`tailscale serve --bg 8000` (or set ATRIUM_ALLOW_NON_LOOPBACK_BIND=true).",
            file=sys.stderr,
        )
        return 2

    uvicorn.run(
        "atrium.main:app",
        host=host,
        port=port,
        reload=args.reload,
        log_level=(args.log_level or settings.log_level).lower(),
    )
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    settings = Settings()
    return asyncio.run(run_stdio_bridge(url=args.url, settings=settings))


async def _mail_add_gmail(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    secret_ref = args.secret_ref or format_op_ref(
        settings.op_vault,
        f"Mail - {args.label}",
        "password",
    )
    existing = await store.get(secret_ref)
    if not existing and not args.secret_ref:
        app_pw = getpass.getpass(f"Gmail App Password for {args.email} (stored in 1Password): ").strip()
        if not app_pw:
            print("Aborted: empty App Password.", file=sys.stderr)
            return 1
        secret_ref = await store.put(
            f"Mail - {args.label}",
            "password",
            app_pw,
            category="Password",
        )

    db = Database(settings.db_path)
    await db.connect()
    try:
        account = await add_mail_account(
            db,
            label=args.label,
            provider="imap",
            email_address=args.email,
            secret_ref=secret_ref,
            config={"host": args.host, "port": args.port, "folder": args.folder},
        )
    finally:
        await db.close()
    print(f"Added Gmail account '{account['label']}' ({account['email_address']}) -> {account['secret_ref']}")
    return 0


async def _mail_add_outlook(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    client_id = args.client_id or await store.get(settings.op_ms_client_id_ref)
    if not client_id:
        print(
            f"Missing Microsoft Entra client_id at {settings.op_ms_client_id_ref!r}. "
            "Store it in 1Password or pass --client-id (which will save it automatically).",
            file=sys.stderr,
        )
        return 1
    if args.client_id:
        await store.put("Microsoft Entra", "client_id", args.client_id, category="API Credential")

    secret_ref, _result = await run_device_code_flow(
        client_id=client_id,
        tenant=args.tenant,
        label=args.label,
        secret_store=store,
    )
    db = Database(settings.db_path)
    await db.connect()
    try:
        account = await add_mail_account(
            db,
            label=args.label,
            provider="ms_graph",
            email_address=args.email,
            secret_ref=secret_ref,
            config={"tenant": args.tenant, "client_id_ref": settings.op_ms_client_id_ref},
        )
    finally:
        await db.close()
    print(f"Added Outlook account '{account['label']}' ({account['email_address']}) -> {account['secret_ref']}")
    return 0


async def _mail_upgrade_outlook(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    db = Database(settings.db_path)
    await db.connect()
    try:
        account = await db.fetchone(
            "SELECT * FROM mail_accounts WHERE label = ?",
            (args.label,),
        )
        if account is None:
            print(f"Mail account {args.label!r} not found.", file=sys.stderr)
            return 1
        if account["provider"] != "ms_graph":
            print(f"Mail account {args.label!r} is not an Outlook/Graph account.", file=sys.stderr)
            return 1

        try:
            cfg = json.loads(account.get("config_json") or "{}")
        except json.JSONDecodeError:
            cfg = {}
        tenant = str(cfg.get("tenant") or "consumers")
        client_id_ref = str(cfg.get("client_id_ref") or settings.op_ms_client_id_ref)
        client_id = await store.get(client_id_ref)
        if not client_id:
            print(f"Missing Microsoft Entra client_id at {client_id_ref!r}.", file=sys.stderr)
            return 1

        secret_ref, _result = await run_upgrade_device_code_flow(
            client_id=client_id,
            tenant=tenant,
            label=args.label,
            secret_store=store,
        )
        cfg["graph_scope_mode"] = "read_write"
        await db.execute(
            "UPDATE mail_accounts SET secret_ref = ?, config_json = ? WHERE id = ?",
            (secret_ref, json.dumps(cfg), account["id"]),
        )
    finally:
        await db.close()
    print(
        f"Upgraded Outlook account '{args.label}' to opt-in Mail.ReadWrite "
        "(filing & drafts enabled; send permission is never requested)."
    )
    return 0


async def _mail_list() -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        rows = await db.fetchall(
            "SELECT id, label, provider, email_address, secret_ref, enabled, last_synced_at, last_error "
            "FROM mail_accounts ORDER BY created_at ASC"
        )
    finally:
        await db.close()
    if not rows:
        print("No mail accounts configured.")
        return 0
    for row in rows:
        state = "enabled" if row["enabled"] else "disabled"
        err = f" | ERROR: {row['last_error']}" if row["last_error"] else ""
        print(
            f"- {row['label']} [{row['provider']}, {state}] {row['email_address']} "
            f"({row['secret_ref']}) synced={row['last_synced_at'] or 'never'}{err}"
        )
    return 0


async def _mail_remove(label: str) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        removed = await remove_mail_account(db, label)
    finally:
        await db.close()
    if not removed:
        print(f"Mail account {label!r} not found.", file=sys.stderr)
        return 1
    print(f"Removed mail account '{label}' (1Password item was left untouched).")
    return 0


async def _mail_sync() -> int:
    import httpx

    settings = Settings()
    store = build_secret_store(settings)
    token = await load_api_token(store, settings)
    if not token:
        print("No Atrium Bearer token configured.", file=sys.stderr)
        return 1
    url = f"http://{settings.host}:{settings.port}/v1/mail/sync"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, headers={"Authorization": f"Bearer {token}"})
        print(json.dumps(resp.json(), indent=2))
        return 0 if resp.status_code in (200, 202) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atrium", description="Atrium local AI hub CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    token_p = sub.add_parser("token", help="Generate/store or show the Bearer token via SecretStore.")
    token_p.add_argument("--show", action="store_true", help="Print the currently stored token.")
    token_p.add_argument("--value", help="Store an explicit token instead of generating one.")
    token_p.set_defaults(func=_cmd_token)

    serve_p = sub.add_parser("serve", help="Run the Atrium FastAPI server on 127.0.0.1.")
    serve_p.add_argument("--host", help="Bind host (default: 127.0.0.1).")
    serve_p.add_argument("--port", type=int, help="Bind port (default: 8000).")
    serve_p.add_argument("--reload", action="store_true", help="Enable auto-reload for dev.")
    serve_p.add_argument("--log-level", help="Uvicorn log level.")
    serve_p.set_defaults(func=_cmd_serve)

    mcp_p = sub.add_parser("mcp", help="Run stdio MCP bridge proxying to localhost /mcp.")
    mcp_p.add_argument("--url", help="Override target Streamable HTTP MCP URL.")
    mcp_p.set_defaults(func=_cmd_mcp)

    mail_p = sub.add_parser("mail", help="Manage strictly read-only mail accounts.")
    mail_sub = mail_p.add_subparsers(dest="mail_command", required=True)

    gmail_p = mail_sub.add_parser("add-gmail", help="Add a read-only Gmail IMAP account.")
    gmail_p.add_argument("--label", required=True)
    gmail_p.add_argument("--email", required=True)
    gmail_p.add_argument("--secret-ref", help="Existing op:// reference (defaults to Mail - <label>/password).")
    gmail_p.add_argument("--host", default="imap.gmail.com")
    gmail_p.add_argument("--port", type=int, default=993)
    gmail_p.add_argument("--folder", default="INBOX")
    gmail_p.set_defaults(func=lambda a: asyncio.run(_mail_add_gmail(a)))

    outlook_p = mail_sub.add_parser("add-outlook", help="Add a read-only Outlook/M365 account (Device Code Flow).")
    outlook_p.add_argument("--label", required=True)
    outlook_p.add_argument("--email", required=True)
    outlook_p.add_argument("--tenant", default="consumers", help="consumers | organizations | <tenant-id>")
    outlook_p.add_argument("--client-id", help="Override Entra Public Client ID.")
    outlook_p.set_defaults(func=lambda a: asyncio.run(_mail_add_outlook(a)))

    mail_list_p = mail_sub.add_parser("list", help="List configured mail accounts.")
    mail_list_p.set_defaults(func=lambda _a: asyncio.run(_mail_list()))

    mail_rm_p = mail_sub.add_parser("remove", help="Remove a mail account from Atrium SQLite.")
    mail_rm_p.add_argument("label")
    mail_rm_p.set_defaults(func=lambda a: asyncio.run(_mail_remove(a.label)))

    mail_sync_p = mail_sub.add_parser("sync", help="Trigger mail.triage on the running Atrium server.")
    mail_sync_p.set_defaults(func=lambda _a: asyncio.run(_mail_sync()))

    upgrade_p = mail_sub.add_parser(
        "upgrade-outlook",
        help="Opt into Mail.ReadWrite for an Outlook/M365 account (read/file/draft only; never sends).",
    )
    upgrade_p.add_argument("--label", required=True)
    upgrade_p.set_defaults(func=lambda a: asyncio.run(_mail_upgrade_outlook(a)))

    up_p = sub.add_parser("up", help="Start Ollama (llm-ctl), Atrium, and Tailscale Serve.")
    up_p.add_argument("--profile", choices=["max", "balanced", "safe"], help="llm-ctl profile.")
    up_p.add_argument("--no-llm", action="store_true", help="Skip starting Ollama via llm-ctl.")
    up_p.add_argument("--no-tailscale", action="store_true", help="Skip enabling Tailscale Serve.")
    up_p.set_defaults(
        func=lambda args: stack_up(
            profile=args.profile,
            with_llm=not args.no_llm,
            with_tailscale=not args.no_tailscale,
        )
    )

    down_p = sub.add_parser("down", help="Stop Tailscale Serve, Atrium, and Ollama (llm-ctl).")
    down_p.add_argument("--keep-llm", action="store_true", help="Leave Ollama running.")
    down_p.add_argument("--keep-tailscale", action="store_true", help="Leave Tailscale Serve enabled.")
    down_p.set_defaults(
        func=lambda args: stack_down(
            with_llm=not args.keep_llm,
            with_tailscale=not args.keep_tailscale,
        )
    )

    status_p = sub.add_parser("status", help="Show status of Atrium, Ollama, and Tailscale Serve.")
    status_p.set_defaults(func=lambda _args: (print_status(get_status()), 0)[1])

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
