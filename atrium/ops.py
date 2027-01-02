"""Lifecycle helpers for starting, stopping, and inspecting the full Atrium stack.

Coordinates:
  - Local or remote LLM backend (hearth / llama.cpp, remote Mac Studio, or Ollama via `llm-ctl`)
  - Atrium FastAPI server (strictly 127.0.0.1:8000, detached with PID + log file)
  - Tailscale Serve private HTTPS proxy (`tailscale serve --bg 8000` / `--https=443 off`)
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from atrium.config import Settings
from atrium.core.secrets import build_secret_store
from atrium.core.security import load_api_token

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
PID_FILE = DATA_DIR / "atrium.pid"
LOG_FILE = DATA_DIR / "atrium.log"


def _find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return None


def find_llm_ctl() -> str | None:
    return _find_binary("llm-ctl", ("~/.local/bin/llm-ctl",))


def find_hearth() -> str | None:
    return _find_binary("hearth", ("~/.local/bin/hearth",))


def find_tailscale() -> str | None:
    return _find_binary(
        "tailscale",
        (
            "/usr/local/bin/tailscale",
            "/opt/homebrew/bin/tailscale",
            "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        ),
    )


def _port_listener_pids(port: int) -> list[int]:
    try:
        out = subprocess.check_output(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return sorted(set(pids))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid_file() -> int | None:
    if not PID_FILE.exists():
        return None
    raw = PID_FILE.read_text(encoding="utf-8").strip()
    if not raw.isdigit():
        return None
    pid = int(raw)
    return pid if _pid_alive(pid) else None


def _http_get_json(
    url: str,
    timeout: float = 2.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError):
        return None
    return None


def _split_base_url(base_url: str) -> tuple[str, str]:
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/v1"):
        return cleaned[:-3], cleaned
    return cleaned, f"{cleaned}/v1"


def _llm_lifecycle_mode(cfg: Settings) -> Literal["hearth", "llm-ctl", "external"]:
    if cfg.llm_lifecycle in ("hearth", "llm-ctl", "external"):
        return cfg.llm_lifecycle
    root_url, _ = _split_base_url(cfg.effective_llm_base_url)
    host = urlparse(root_url).hostname
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if cfg.effective_llm_provider == "ollama" and is_loopback:
        return "llm-ctl"
    return "external"


def _probe_llm(cfg: Settings) -> dict[str, Any]:
    base_url = cfg.effective_llm_base_url
    root_url, v1_url = _split_base_url(base_url)
    lifecycle = _llm_lifecycle_mode(cfg)
    headers: dict[str, str] = {}
    if cfg.llm_api_key and cfg.llm_api_key.strip():
        headers["Authorization"] = f"Bearer {cfg.llm_api_key.strip()}"

    models_payload = _http_get_json(f"{v1_url}/models", timeout=1.5, headers=headers)
    if models_payload is None:
        return {
            "url": base_url,
            "running": False,
            "models": [],
            "available_count": 0,
            "lifecycle": lifecycle,
        }

    raw_data = models_payload.get("data", [])
    items = [m for m in raw_data if isinstance(m, dict)] if isinstance(raw_data, list) else []
    # Skip Splash alias entries (carrying `root`) so aliases are not double-counted.
    primary_items = [m for m in items if not m.get("root")] or items
    available_ids = [
        str(m.get("id") or m.get("name"))
        for m in primary_items
        if (m.get("id") or m.get("name"))
    ]

    loaded_models: list[str] = []
    if cfg.effective_llm_provider == "ollama" or lifecycle == "llm-ctl":
        ollama_ps = _http_get_json(f"{root_url}/api/ps", timeout=1.5, headers=headers)
        if ollama_ps is not None:
            loaded_models = [
                str(m.get("name") or m.get("model"))
                for m in ollama_ps.get("models", [])
                if isinstance(m, dict) and (m.get("name") or m.get("model"))
            ]
    else:
        loaded_models = available_ids

    return {
        "url": base_url,
        "running": True,
        "models": loaded_models,
        "available_count": len(available_ids),
        "lifecycle": lifecycle,
    }


def _tailscale_serve_url() -> str | None:
    ts = find_tailscale()
    if not ts:
        return None
    try:
        out = subprocess.check_output([ts, "serve", "status"], text=True, stderr=subprocess.DEVNULL, timeout=4)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("https://"):
            return stripped.split()[0]
    return None


def _wired_limit_mb() -> str | None:
    try:
        return subprocess.check_output(
            ["sysctl", "-n", "iogpu.wired_limit_mb"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _wait_for_health(url: str, timeout_seconds: float = 10.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        data = _http_get_json(url, timeout=1.0)
        if data is not None:
            return data
        time.sleep(0.25)
    return None


def _wait_for_port_closed(port: int, timeout_seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not _port_listener_pids(port):
            return True
        time.sleep(0.15)
    return not _port_listener_pids(port)


def _is_token_configured(cfg: Settings) -> bool:
    if cfg.api_token and cfg.api_token.strip():
        return True
    try:
        store = build_secret_store(cfg)
        return bool(asyncio.run(load_api_token(store, cfg)))
    except Exception as exc:
        print(f"Warning: secret store lookup failed ({exc})", file=sys.stderr)
        return False


def get_status(
    settings: Settings | None = None,
    *,
    token_configured: bool | None = None,
) -> dict[str, Any]:
    cfg = settings or Settings()
    health_url = f"http://{cfg.host}:{cfg.port}/health"
    atrium_pids = _port_listener_pids(cfg.port)
    managed_pid = _read_pid_file()
    atrium_health = _http_get_json(health_url, timeout=1.5) if atrium_pids else None

    llm = _probe_llm(cfg)

    if token_configured is None:
        token_configured = _is_token_configured(cfg)

    return {
        "atrium_url": f"http://{cfg.host}:{cfg.port}",
        "atrium_running": bool(atrium_pids),
        "atrium_pids": atrium_pids,
        "atrium_managed_pid": managed_pid,
        "atrium_health": atrium_health,
        "llm_url": llm["url"],
        "llm_running": llm["running"],
        "llm_loaded_models": llm["models"],
        "llm_available_models_count": llm["available_count"],
        "llm_lifecycle": llm["lifecycle"],
        # Backward-compatible aliases.
        "ollama_url": llm["url"],
        "ollama_running": llm["running"],
        "ollama_loaded_models": llm["models"],
        "tailscale_installed": find_tailscale() is not None,
        "tailscale_serve_url": _tailscale_serve_url(),
        "wired_limit_mb": _wired_limit_mb(),
        "token_configured": token_configured,
    }


def print_status(status: dict[str, Any]) -> None:
    # Atrium
    if status["atrium_running"]:
        pids = ",".join(str(p) for p in status["atrium_pids"])
        health_state = (status["atrium_health"] or {}).get("status", "unknown")
        print(f"Atrium:    ON  ({status['atrium_url']}, pid={pids}, health={health_state})")
    else:
        print(f"Atrium:    OFF ({status['atrium_url']})")

    # LLM backend
    llm_url = status.get("llm_url", status.get("ollama_url", ""))
    llm_running = status.get("llm_running", status.get("ollama_running", False))
    llm_models = status.get("llm_loaded_models", status.get("ollama_loaded_models", []))
    lifecycle = status.get("llm_lifecycle", "llm-ctl")
    if llm_running:
        models = ", ".join(llm_models) or "none loaded"
        print(f"LLM:       ON  ({llm_url}, models={models})")
    else:
        print(f"LLM:       OFF ({llm_url}, lifecycle={lifecycle})")

    # Tailscale Serve
    ts_url = status["tailscale_serve_url"]
    if ts_url:
        print(f"Tailscale: ON  ({ts_url})")
    elif status["tailscale_installed"]:
        print("Tailscale: OFF (no active serve config)")
    else:
        print("Tailscale: NOT INSTALLED")

    # Extras
    extras: list[str] = []
    if status["wired_limit_mb"] is not None:
        extras.append(f"wired_limit_mb={status['wired_limit_mb']}")
    extras.append(f"token={'configured' if status['token_configured'] else 'MISSING'}")
    print(f"System:    {', '.join(extras)}")


def stack_up(
    *,
    profile: str | None = None,
    with_llm: bool = True,
    with_tailscale: bool = True,
    settings: Settings | None = None,
) -> int:
    """Start the configured LLM backend (`hearth` / `llm-ctl`), Atrium, and Tailscale Serve."""
    cfg = settings or Settings()

    token_configured = _is_token_configured(cfg)
    if not token_configured:
        print(
            "Warning: No Bearer token found in 1Password or ATRIUM_API_TOKEN. "
            "Run `atrium token` before connecting clients.",
            file=sys.stderr,
        )

    # 1. Start or check the configured LLM backend
    if with_llm:
        llm = _probe_llm(cfg)
        if llm["running"] and not (profile and llm["lifecycle"] in ("hearth", "llm-ctl")):
            print(f"LLM server already reachable at {llm['url']}.")
        elif llm["lifecycle"] == "hearth":
            hearth = find_hearth()
            if not hearth:
                print("Error: `hearth` not found. Start llama-server manually or pass --no-llm.", file=sys.stderr)
                return 1
            cmd = [hearth, "start"]
            if profile:
                cmd.extend(["--profile", profile])
            print(f"Starting llama.cpp ({' '.join(cmd)})...")
            rc = subprocess.call(cmd)
            if rc != 0:
                return rc
        elif llm["lifecycle"] == "llm-ctl":
            llm_ctl = find_llm_ctl()
            if not llm_ctl:
                print("Error: `llm-ctl` not found. Start Ollama manually or pass --no-llm.", file=sys.stderr)
                return 1
            cmd = [llm_ctl, "on"]
            if profile:
                cmd.extend(["--profile", profile])
            print(f"Starting Ollama ({' '.join(cmd)})...")
            rc = subprocess.call(cmd)
            if rc != 0:
                return rc
        else:
            print(
                f"Warning: External LLM server at {llm['url']} is not reachable. "
                "Start it separately (e.g. `llama-server --models-preset ~/.cache/llama.cpp/models.ini --port 8080`).",
                file=sys.stderr,
            )

    # 2. Start Atrium detached on loopback
    existing_pids = _port_listener_pids(cfg.port)
    if existing_pids:
        print(f"Atrium already listening on {cfg.host}:{cfg.port} (pid={existing_pids}).")
    else:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["ATRIUM_HOST"] = cfg.host
        env["ATRIUM_PORT"] = str(cfg.port)
        with LOG_FILE.open("ab") as log_fp:
            proc = subprocess.Popen(
                [sys.executable, "-m", "atrium.cli", "serve", "--host", cfg.host, "--port", str(cfg.port)],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=log_fp,
                start_new_session=True,
            )
        PID_FILE.write_text(f"{proc.pid}\n", encoding="utf-8")
        health = _wait_for_health(f"http://{cfg.host}:{cfg.port}/health", timeout_seconds=30.0)
        if health is None:
            print(
                f"Error: Atrium failed to become healthy on {cfg.host}:{cfg.port}. "
                f"Check {LOG_FILE}",
                file=sys.stderr,
            )
            return 1
        print(f"Started Atrium (pid={proc.pid}, log={LOG_FILE}).")

    # 3. Enable Tailscale Serve
    if with_tailscale:
        ts = find_tailscale()
        if not ts:
            print("Tailscale CLI not found; skipping remote HTTPS proxy.")
        else:
            current_url = _tailscale_serve_url()
            if current_url:
                print(f"Tailscale Serve already active ({current_url}).")
            else:
                print(f"Enabling Tailscale Serve (https -> http://{cfg.host}:{cfg.port})...")
                rc = subprocess.call([ts, "serve", "--bg", str(cfg.port)])
                if rc != 0:
                    print("Warning: `tailscale serve` returned non-zero status.", file=sys.stderr)

    print("")
    print_status(get_status(cfg, token_configured=token_configured))
    return 0


def stack_down(
    *,
    with_llm: bool = True,
    with_tailscale: bool = True,
    settings: Settings | None = None,
) -> int:
    """Stop Tailscale Serve, Atrium, and the managed LLM backend (`hearth` / `llm-ctl`)."""
    cfg = settings or Settings()

    # 1. Disable Tailscale Serve
    if with_tailscale:
        ts = find_tailscale()
        if ts and _tailscale_serve_url():
            print("Disabling Tailscale Serve...")
            subprocess.call([ts, "serve", "--https=443", "off"])
        elif ts:
            print("Tailscale Serve is already off.")

    # 2. Stop Atrium (PID file + any stray listener on configured port)
    targets: set[int] = set(_port_listener_pids(cfg.port))
    managed_pid = _read_pid_file()
    if managed_pid:
        targets.add(managed_pid)

    if targets:
        print(f"Stopping Atrium (pid={sorted(targets)})...")
        for pid in targets:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if not _wait_for_port_closed(cfg.port, timeout_seconds=5.0):
            for pid in _port_listener_pids(cfg.port):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    else:
        print(f"Atrium is already stopped (port {cfg.port}).")

    if PID_FILE.exists():
        PID_FILE.unlink()

    # 3. Stop the managed LLM backend when configured
    if with_llm:
        lifecycle = _llm_lifecycle_mode(cfg)
        if lifecycle == "hearth":
            hearth = find_hearth()
            if hearth:
                print("Stopping llama.cpp (`hearth stop`)...")
                subprocess.call([hearth, "stop"])
            else:
                print("`hearth` not found; skipping llama.cpp shutdown.")
        elif lifecycle == "llm-ctl":
            llm_ctl = find_llm_ctl()
            if llm_ctl:
                print("Stopping Ollama (`llm-ctl off`)...")
                subprocess.call([llm_ctl, "off"])
            else:
                print("`llm-ctl` not found; skipping Ollama shutdown.")
        else:
            print(
                f"LLM backend is externally managed ({cfg.effective_llm_base_url}); "
                "skipping shutdown."
            )

    print("")
    print_status(get_status(cfg))
    return 0
