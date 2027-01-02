"""CLI helpers for Atrium token management, serving, MCP stdio bridge, and mail accounts."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys

import uvicorn

from atrium.config import Settings
from atrium.core.auth import (
    ADMIN_USER_ID,
    create_invite,
    create_user_token,
    get_user_by_email,
    list_users,
    sync_admin_user_from_settings,
)
from atrium.core.db import Database
from atrium.core.secrets import build_secret_store, format_op_ref
from atrium.core.security import generate_token, load_api_token, store_api_token
from atrium.mcp.stdio_bridge import run_stdio_bridge
from atrium.modules.mail.module import (
    add_mail_account,
    mail_secret_item_title,
    remove_mail_account,
)
from atrium.modules.mail.providers.ms_graph import (
    run_device_code_flow,
    run_upgrade_device_code_flow,
)
from atrium.modules.tasks.module import (
    add_task_account,
    default_task_provider_factory,
    remove_task_account,
    tasks_secret_item_title,
)
from atrium.modules.tasks.providers.ticktick import TickTickProvider, run_ticktick_oauth_flow
from atrium.modules.tasks.sync import sync_task_account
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


async def _resolve_cli_user(
    db: Database,
    settings: Settings,
    user_selector: str | None,
) -> tuple[str, str]:
    """Resolve optional `--user <email|slug>` to `(user_id, slug)`, defaulting to admin."""
    await sync_admin_user_from_settings(db, settings)
    if not user_selector:
        row = await db.fetchone("SELECT id, slug FROM users WHERE id = ?", (ADMIN_USER_ID,))
        return (row["id"], row["slug"]) if row else (ADMIN_USER_ID, "admin")
    cleaned = user_selector.strip().lower()
    row = await db.fetchone(
        "SELECT id, slug FROM users WHERE lower(email) = ? OR lower(slug) = ?",
        (cleaned, cleaned),
    )
    if row is None:
        raise LookupError(f"User {user_selector!r} not found.")
    return str(row["id"]), str(row["slug"])


async def _mail_add_gmail(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    db = Database(settings.db_path)
    await db.connect()
    try:
        try:
            user_id, user_slug = await _resolve_cli_user(db, settings, getattr(args, "user", None))
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        item_title = mail_secret_item_title(args.label, user_id=user_id, user_slug=user_slug)
        secret_ref = args.secret_ref or format_op_ref(
            settings.op_vault,
            item_title,
            "password",
        )
        existing = await store.get(secret_ref)
        if not existing and not args.secret_ref:
            app_pw = getpass.getpass(f"Gmail App Password for {args.email} (stored in 1Password): ").strip()
            if not app_pw:
                print("Aborted: empty App Password.", file=sys.stderr)
                return 1
            secret_ref = await store.put(
                item_title,
                "password",
                app_pw,
                category="Password",
            )

        cfg = {"host": args.host, "port": args.port, "folder": args.folder}
        if getattr(args, "drafts_folder", None):
            cfg["drafts_folder"] = args.drafts_folder
        account = await add_mail_account(
            db,
            user_id=user_id,
            label=args.label,
            provider="imap",
            email_address=args.email,
            secret_ref=secret_ref,
            config=cfg,
            filing_mode=getattr(args, "filing_mode", None),
        )
    finally:
        await db.close()
    print(f"Added Gmail account '{account['label']}' for {user_slug} ({account['email_address']}) -> {account['secret_ref']}")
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

    db = Database(settings.db_path)
    await db.connect()
    try:
        try:
            user_id, user_slug = await _resolve_cli_user(db, settings, getattr(args, "user", None))
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        item_title = mail_secret_item_title(args.label, user_id=user_id, user_slug=user_slug)
        secret_ref, _result = await run_device_code_flow(
            client_id=client_id,
            tenant=args.tenant,
            label=args.label,
            secret_store=store,
            item_title=item_title,
        )
        account = await add_mail_account(
            db,
            user_id=user_id,
            label=args.label,
            provider="ms_graph",
            email_address=args.email,
            secret_ref=secret_ref,
            config={"tenant": args.tenant, "client_id_ref": settings.op_ms_client_id_ref},
            filing_mode=getattr(args, "filing_mode", None),
        )
    finally:
        await db.close()
    print(f"Added Outlook account '{account['label']}' for {user_slug} ({account['email_address']}) -> {account['secret_ref']}")
    return 0


async def _mail_upgrade_outlook(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    db = Database(settings.db_path)
    await db.connect()
    try:
        try:
            user_id, user_slug = await _resolve_cli_user(db, settings, getattr(args, "user", None))
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        account = await db.fetchone(
            "SELECT * FROM mail_accounts WHERE label = ? AND user_id = ?",
            (args.label, user_id),
        )
        if account is None:
            print(f"Mail account {args.label!r} not found for user {user_slug!r}.", file=sys.stderr)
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

        item_title = mail_secret_item_title(args.label, user_id=user_id, user_slug=user_slug)
        secret_ref, _result = await run_upgrade_device_code_flow(
            client_id=client_id,
            tenant=tenant,
            label=args.label,
            secret_store=store,
            item_title=item_title,
        )
        cfg["graph_scope_mode"] = "read_write"
        await db.execute(
            "UPDATE mail_accounts SET secret_ref = ?, config_json = ? WHERE id = ? AND user_id = ?",
            (secret_ref, json.dumps(cfg), account["id"], user_id),
        )
    finally:
        await db.close()
    print(
        f"Upgraded Outlook account '{args.label}' ({user_slug}) to opt-in Mail.ReadWrite "
        "(filing & drafts enabled; send permission is never requested)."
    )
    return 0


async def _mail_list(user_selector: str | None = None) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        if user_selector:
            try:
                user_id, _slug = await _resolve_cli_user(db, settings, user_selector)
            except LookupError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            rows = await db.fetchall(
                """
                SELECT a.id, a.label, a.provider, a.email_address, a.secret_ref, a.enabled,
                       a.filing_mode, a.last_synced_at, a.last_error, u.slug AS user_slug
                FROM mail_accounts a
                LEFT JOIN users u ON u.id = a.user_id
                WHERE a.user_id = ?
                ORDER BY a.created_at ASC
                """,
                (user_id,),
            )
        else:
            rows = await db.fetchall(
                """
                SELECT a.id, a.label, a.provider, a.email_address, a.secret_ref, a.enabled,
                       a.filing_mode, a.last_synced_at, a.last_error, u.slug AS user_slug
                FROM mail_accounts a
                LEFT JOIN users u ON u.id = a.user_id
                ORDER BY a.created_at ASC
                """
            )
    finally:
        await db.close()
    if not rows:
        print("No mail accounts configured.")
        return 0
    for row in rows:
        state = "enabled" if row["enabled"] else "disabled"
        mode = row.get("filing_mode") or f"inherit({settings.mail_filing_mode})"
        owner = row.get("user_slug") or "admin"
        err = f" | ERROR: {row['last_error']}" if row["last_error"] else ""
        print(
            f"- [{owner}] {row['label']} [{row['provider']}, {state}, filing={mode}] {row['email_address']} "
            f"({row['secret_ref']}) synced={row['last_synced_at'] or 'never'}{err}"
        )
    return 0


async def _mail_remove(label: str, user_selector: str | None = None) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        try:
            user_id, user_slug = await _resolve_cli_user(db, settings, user_selector)
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        removed = await remove_mail_account(db, label, user_id=user_id)
    finally:
        await db.close()
    if not removed:
        print(f"Mail account {label!r} not found for user {user_slug!r}.", file=sys.stderr)
        return 1
    print(f"Removed mail account '{label}' for {user_slug} (1Password item was left untouched).")
    return 0


async def _user_list() -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        await sync_admin_user_from_settings(db, settings)
        users = await list_users(db)
    finally:
        await db.close()
    for u in users:
        state = "active" if u["active"] else "disabled"
        print(
            f"- {u['id']} [{u['role']}, {state}] {u['slug']} <{u['email']}> "
            f"({u['display_name']}) passkeys={u['passkey_count']} tokens={u['active_token_count']}"
        )
    return 0


async def _user_invite(args: argparse.Namespace) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        await sync_admin_user_from_settings(db, settings)
        invite, raw_token = await create_invite(
            db,
            email=args.email,
            display_name=args.name or "",
            slug=args.slug,
            role=args.role,
            created_by=ADMIN_USER_ID,
            ttl_minutes=settings.invite_ttl_minutes,
        )
    finally:
        await db.close()
    print(f"Invite created for {invite['email']} (role={invite['role']}, expires={invite['expires_at']})")
    print(f"Invite link path: /ui#invite={raw_token}")
    print(f"Raw token (shown once): {raw_token}")
    return 0


async def _user_recover(args: argparse.Namespace) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        await sync_admin_user_from_settings(db, settings)
        user = await get_user_by_email(db, args.email)
        if user is None:
            print(f"User with email {args.email!r} not found.", file=sys.stderr)
            return 1
        invite, raw_token = await create_invite(
            db,
            email=user["email"],
            display_name=user["display_name"],
            target_user_id=user["id"],
            created_by=ADMIN_USER_ID,
            ttl_minutes=settings.invite_ttl_minutes,
        )
    finally:
        await db.close()
    print(f"Passkey enrollment/recovery invite created for {user['email']} (expires={invite['expires_at']})")
    print(f"Open: /ui#invite={raw_token}")
    print(f"Raw token (shown once): {raw_token}")
    return 0


async def _user_token_create(args: argparse.Namespace) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        await sync_admin_user_from_settings(db, settings)
        user = await get_user_by_email(db, args.email)
        if user is None:
            print(f"User with email {args.email!r} not found.", file=sys.stderr)
            return 1
        scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
        meta, raw_token = await create_user_token(
            db,
            user_id=user["id"],
            name=args.name,
            scopes=scopes,
            expires_days=args.expires_days,
        )
    finally:
        await db.close()
    print(f"Created token '{meta['name']}' for {user['email']} scopes={meta['scopes']}")
    print(f"Token (shown once — stored SHA-256 hashed only): {raw_token}")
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


async def _tasks_add_ticktick(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    db = Database(settings.db_path)
    await db.connect()
    try:
        try:
            user_id, user_slug = await _resolve_cli_user(db, settings, getattr(args, "user", None))
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        item_title = tasks_secret_item_title(args.label, user_id=user_id, user_slug=user_slug)
        secret_ref = args.secret_ref or format_op_ref(settings.op_vault, item_title, "token")
        cfg: dict[str, str] = {"timezone": args.timezone or settings.tasks_default_timezone}
        if args.inbox_project_id:
            cfg["inbox_project_id"] = args.inbox_project_id.strip()

        if args.oauth:
            cid_ref = format_op_ref(settings.op_vault, "TickTick OAuth", "client_id")
            csec_ref = format_op_ref(settings.op_vault, "TickTick OAuth", "client_secret")
            client_id = args.client_id or await store.get(cid_ref)
            if not client_id:
                client_id = input("TickTick OAuth client_id (stored in 1Password): ").strip()
            if not client_id:
                print("Aborted: empty client_id.", file=sys.stderr)
                return 1
            await store.put("TickTick OAuth", "client_id", client_id, category="API Credential")

            client_secret = await store.get(csec_ref)
            if not client_secret:
                client_secret = getpass.getpass("TickTick OAuth client_secret (stored in 1Password): ").strip()
            if not client_secret:
                print("Aborted: empty client_secret.", file=sys.stderr)
                return 1
            await store.put("TickTick OAuth", "client_secret", client_secret, category="API Credential")

            token_payload = await run_ticktick_oauth_flow(
                client_id=client_id,
                client_secret=client_secret,
                redirect_port=args.redirect_port,
            )
            access_token = str(token_payload["access_token"]).strip()
            secret_ref = await store.put(item_title, "token", access_token, category="API Credential")
            cfg["auth_mode"] = "oauth"
        else:
            existing = await store.get(secret_ref)
            if not existing and not args.secret_ref:
                raw_token = getpass.getpass(
                    "TickTick API Token (Settings > Account > API Token, stored in 1Password): "
                ).strip()
                if not raw_token:
                    print("Aborted: empty TickTick API token.", file=sys.stderr)
                    return 1
                secret_ref = await store.put(item_title, "token", raw_token, category="API Credential")
            cfg["auth_mode"] = "token"

        provider = TickTickProvider(
            secret_ref=secret_ref,
            secret_store=store,
            inbox_project_id=cfg.get("inbox_project_id"),
            default_timezone=cfg["timezone"],
            timeout_seconds=settings.tasks_api_timeout_seconds,
        )
        projects = await provider.list_projects()

        account = await add_task_account(
            db,
            user_id=user_id,
            label=args.label,
            provider="ticktick",
            secret_ref=secret_ref,
            config=cfg,
        )
        sync_res = await sync_task_account(db, account=account, provider=provider)
    finally:
        await db.close()

    print(
        f"Connected TickTick account '{account['label']}' for {user_slug} ({account['secret_ref']}). "
        f"Synced {sync_res['projects_synced']} projects ({len(projects)} visible) and {sync_res['open_tasks']} open tasks."
    )
    return 0


async def _tasks_list(user_selector: str | None = None) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        if user_selector:
            try:
                user_id, _slug = await _resolve_cli_user(db, settings, user_selector)
            except LookupError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            rows = await db.fetchall(
                """
                SELECT a.label, a.provider, a.secret_ref, a.enabled, a.last_synced_at, a.last_error,
                       u.slug AS user_slug
                FROM task_accounts a
                LEFT JOIN users u ON u.id = a.user_id
                WHERE a.user_id = ?
                ORDER BY a.created_at ASC
                """,
                (user_id,),
            )
        else:
            rows = await db.fetchall(
                """
                SELECT a.label, a.provider, a.secret_ref, a.enabled, a.last_synced_at, a.last_error,
                       u.slug AS user_slug
                FROM task_accounts a
                LEFT JOIN users u ON u.id = a.user_id
                ORDER BY a.created_at ASC
                """
            )
    finally:
        await db.close()
    if not rows:
        print("No task accounts configured.")
        return 0
    for row in rows:
        state = "enabled" if row["enabled"] else "disabled"
        owner = row.get("user_slug") or "admin"
        err = f" | ERROR: {row['last_error']}" if row["last_error"] else ""
        print(
            f"- [{owner}] {row['label']} [{row['provider']}, {state}] "
            f"({row['secret_ref']}) synced={row['last_synced_at'] or 'never'}{err}"
        )
    return 0


async def _tasks_sync(args: argparse.Namespace) -> int:
    settings = Settings()
    store = build_secret_store(settings)
    db = Database(settings.db_path)
    await db.connect()
    try:
        sql = "SELECT * FROM task_accounts WHERE enabled = 1"
        params: list[str] = []
        if args.user:
            try:
                user_id, _slug = await _resolve_cli_user(db, settings, args.user)
            except LookupError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            sql += " AND user_id = ?"
            params.append(user_id)
        if args.label:
            sql += " AND label = ?"
            params.append(args.label.strip())
        sql += " ORDER BY created_at ASC"
        accounts = await db.fetchall(sql, params)
        if not accounts:
            print("No enabled task accounts found.")
            return 0
        exit_code = 0
        for account in accounts:
            try:
                provider = default_task_provider_factory(account, store, settings)
                res = await sync_task_account(db, account=account, provider=provider)
                print(json.dumps(res, indent=2))
            except Exception as exc:
                print(f"Sync failed for '{account['label']}': {exc}", file=sys.stderr)
                exit_code = 1
        return exit_code
    finally:
        await db.close()


async def _tasks_remove(label: str, user_selector: str | None = None) -> int:
    settings = Settings()
    db = Database(settings.db_path)
    await db.connect()
    try:
        try:
            user_id, user_slug = await _resolve_cli_user(db, settings, user_selector)
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        removed = await remove_task_account(db, label, user_id=user_id)
    finally:
        await db.close()
    if not removed:
        print(f"Task account {label!r} not found for user {user_slug!r}.", file=sys.stderr)
        return 1
    print(f"Removed task account '{label}' for {user_slug} (1Password item was left untouched).")
    return 0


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

    mail_p = sub.add_parser("mail", help="Manage mail accounts (safe filing & drafts; never sends/deletes).")
    mail_sub = mail_p.add_subparsers(dest="mail_command", required=True)

    gmail_p = mail_sub.add_parser("add-gmail", help="Add a Gmail/IMAP mail account.")
    gmail_p.add_argument("--label", required=True)
    gmail_p.add_argument("--email", required=True)
    gmail_p.add_argument("--user", help="Owner user email or slug (defaults to admin).")
    gmail_p.add_argument("--secret-ref", help="Existing op:// reference (defaults to Mail - <label>/password).")
    gmail_p.add_argument("--host", default="imap.gmail.com")
    gmail_p.add_argument("--port", type=int, default=993)
    gmail_p.add_argument("--folder", default="INBOX")
    gmail_p.add_argument("--drafts-folder", help="Optional custom IMAP Drafts mailbox.")
    gmail_p.add_argument("--filing-mode", choices=["shadow", "label_only", "auto_file"])
    gmail_p.set_defaults(func=lambda a: asyncio.run(_mail_add_gmail(a)))

    outlook_p = mail_sub.add_parser("add-outlook", help="Add an Outlook/M365 account (Device Code Flow).")
    outlook_p.add_argument("--label", required=True)
    outlook_p.add_argument("--email", required=True)
    outlook_p.add_argument("--user", help="Owner user email or slug (defaults to admin).")
    outlook_p.add_argument("--tenant", default="consumers", help="consumers | organizations | <tenant-id>")
    outlook_p.add_argument("--client-id", help="Override Entra Public Client ID.")
    outlook_p.add_argument("--filing-mode", choices=["shadow", "label_only", "auto_file"])
    outlook_p.set_defaults(func=lambda a: asyncio.run(_mail_add_outlook(a)))

    mail_list_p = mail_sub.add_parser("list", help="List configured mail accounts.")
    mail_list_p.add_argument("--user", help="Filter by user email or slug.")
    mail_list_p.set_defaults(func=lambda a: asyncio.run(_mail_list(a.user)))

    mail_rm_p = mail_sub.add_parser("remove", help="Remove a mail account from Atrium SQLite.")
    mail_rm_p.add_argument("label")
    mail_rm_p.add_argument("--user", help="Owner user email or slug (defaults to admin).")
    mail_rm_p.set_defaults(func=lambda a: asyncio.run(_mail_remove(a.label, a.user)))

    mail_sync_p = mail_sub.add_parser("sync", help="Trigger mail.triage on the running Atrium server.")
    mail_sync_p.set_defaults(func=lambda _a: asyncio.run(_mail_sync()))

    upgrade_p = mail_sub.add_parser(
        "upgrade-outlook",
        help="Opt into Mail.ReadWrite for an Outlook/M365 account (read/file/draft only; never sends).",
    )
    upgrade_p.add_argument("--label", required=True)
    upgrade_p.add_argument("--user", help="Owner user email or slug (defaults to admin).")
    upgrade_p.set_defaults(func=lambda a: asyncio.run(_mail_upgrade_outlook(a)))

    tasks_p = sub.add_parser("tasks", help="Manage connected task providers (TickTick).")
    tasks_sub = tasks_p.add_subparsers(dest="tasks_command", required=True)

    tt_p = tasks_sub.add_parser("add-ticktick", help="Connect a TickTick account via API token or OAuth 2.0.")
    tt_p.add_argument("--label", default="ticktick", help="Account label (default: ticktick).")
    tt_p.add_argument("--user", help="Owner user email or slug (defaults to admin).")
    tt_p.add_argument(
        "--timezone",
        help="IANA timezone for due-date buckets (defaults to ATRIUM_TASKS_DEFAULT_TIMEZONE).",
    )
    tt_p.add_argument("--inbox-project-id", help="Optional internal TickTick inbox project ID (e.g. inbox12345).")
    tt_p.add_argument("--secret-ref", help="Existing op:// reference (defaults to Tasks - <label>/token).")
    tt_p.add_argument("--oauth", action="store_true", help="Use OAuth 2.0 loopback flow instead of API Token.")
    tt_p.add_argument("--client-id", help="TickTick OAuth client_id (for --oauth).")
    tt_p.add_argument("--redirect-port", type=int, default=8765, help="Localhost callback port for --oauth.")
    tt_p.set_defaults(func=lambda a: asyncio.run(_tasks_add_ticktick(a)))

    t_list_p = tasks_sub.add_parser("list", help="List configured task accounts.")
    t_list_p.add_argument("--user", help="Filter by user email or slug.")
    t_list_p.set_defaults(func=lambda a: asyncio.run(_tasks_list(a.user)))

    t_sync_p = tasks_sub.add_parser("sync", help="Sync enabled task accounts into Atrium SQLite.")
    t_sync_p.add_argument("--user", help="Filter by user email or slug.")
    t_sync_p.add_argument("--label", help="Sync only one account label.")
    t_sync_p.set_defaults(func=lambda a: asyncio.run(_tasks_sync(a)))

    t_rm_p = tasks_sub.add_parser("remove", help="Remove a task account from Atrium SQLite.")
    t_rm_p.add_argument("label")
    t_rm_p.add_argument("--user", help="Owner user email or slug (defaults to admin).")
    t_rm_p.set_defaults(func=lambda a: asyncio.run(_tasks_remove(a.label, a.user)))

    user_p = sub.add_parser("user", help="Manage multi-user accounts, passkey invites, and scoped tokens.")
    user_sub = user_p.add_subparsers(dest="user_command", required=True)

    u_list_p = user_sub.add_parser("list", help="List users and passkey/token counts.")
    u_list_p.set_defaults(func=lambda _a: asyncio.run(_user_list()))

    u_inv_p = user_sub.add_parser("invite", help="Create a 15-min single-use invite for a new user.")
    u_inv_p.add_argument("--email", required=True)
    u_inv_p.add_argument("--name", default="")
    u_inv_p.add_argument("--slug")
    u_inv_p.add_argument("--role", choices=["member", "admin"], default="member")
    u_inv_p.set_defaults(func=lambda a: asyncio.run(_user_invite(a)))

    u_rec_p = user_sub.add_parser("recover", help="Create a 15-min passkey enrollment/recovery link.")
    u_rec_p.add_argument("--email", required=True)
    u_rec_p.set_defaults(func=lambda a: asyncio.run(_user_recover(a)))

    u_tok_p = user_sub.add_parser("token-create", help="Mint a SHA-256 hashed scoped PAT for a user.")
    u_tok_p.add_argument("--email", required=True)
    u_tok_p.add_argument("--name", required=True)
    u_tok_p.add_argument("--scopes", default="mcp,mail:read,chat")
    u_tok_p.add_argument("--expires-days", type=int)
    u_tok_p.set_defaults(func=lambda a: asyncio.run(_user_token_create(a)))

    up_p = sub.add_parser("up", help="Start the LLM backend (hearth or llm-ctl), Atrium, and Tailscale Serve.")
    up_p.add_argument("--profile", choices=["max", "balanced", "safe"], help="GPU memory profile (hearth or llm-ctl).")
    up_p.add_argument("--no-llm", action="store_true", help="Skip checking or starting the LLM backend.")
    up_p.add_argument("--no-tailscale", action="store_true", help="Skip enabling Tailscale Serve.")
    up_p.set_defaults(
        func=lambda args: stack_up(
            profile=args.profile,
            with_llm=not args.no_llm,
            with_tailscale=not args.no_tailscale,
        )
    )

    down_p = sub.add_parser("down", help="Stop Tailscale Serve, Atrium, and the LLM backend (hearth or llm-ctl).")
    down_p.add_argument("--keep-llm", action="store_true", help="Leave the LLM backend running.")
    down_p.add_argument("--keep-tailscale", action="store_true", help="Leave Tailscale Serve enabled.")
    down_p.set_defaults(
        func=lambda args: stack_down(
            with_llm=not args.keep_llm,
            with_tailscale=not args.keep_tailscale,
        )
    )

    status_p = sub.add_parser("status", help="Show status of Atrium, the LLM backend, and Tailscale Serve.")
    status_p.set_defaults(func=lambda _args: (print_status(get_status()), 0)[1])

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
