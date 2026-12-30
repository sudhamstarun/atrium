"""Small CLI helper for Atrium token management and local loopback serving."""

from __future__ import annotations

import argparse
import sys

import uvicorn

from atrium.config import Settings
from atrium.core.security import generate_token, load_secret, store_secret
from atrium.ops import get_status, print_status, stack_down, stack_up

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _cmd_token(args: argparse.Namespace) -> int:
    settings = Settings()
    service = args.service or settings.keyring_service
    username = args.name or settings.keyring_username

    if args.show:
        secret = load_secret(
            username,
            service=service,
            env_fallback=settings.api_token,
            keyring_enabled=True,
        )
        if not secret:
            print(
                f"No token found in Keychain (service={service!r}, account={username!r}).",
                file=sys.stderr,
            )
            return 1
        print(secret)
        return 0

    token = args.value or generate_token()
    store_secret(username, token, service=service)
    print(f"Stored token in Keychain (service={service!r}, account={username!r}).")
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atrium", description="Atrium local AI hub CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    token_p = sub.add_parser("token", help="Generate/store or show the Bearer token in Keychain.")
    token_p.add_argument("--show", action="store_true", help="Print the currently stored token.")
    token_p.add_argument("--value", help="Store an explicit token instead of generating one.")
    token_p.add_argument("--service", help="Override Keychain service name (default: atrium).")
    token_p.add_argument("--name", help="Override Keychain account/key name (default: api_token).")
    token_p.set_defaults(func=_cmd_token)

    serve_p = sub.add_parser("serve", help="Run the Atrium FastAPI server on 127.0.0.1.")
    serve_p.add_argument("--host", help="Bind host (default: 127.0.0.1).")
    serve_p.add_argument("--port", type=int, help="Bind port (default: 8000).")
    serve_p.add_argument("--reload", action="store_true", help="Enable auto-reload for dev.")
    serve_p.add_argument("--log-level", help="Uvicorn log level.")
    serve_p.set_defaults(func=_cmd_serve)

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
