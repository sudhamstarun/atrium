"""Unit tests for `atrium up` / `atrium down` / `atrium status` orchestration."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from atrium import ops
from tests.conftest import make_settings


def test_print_status_formats_components(capsys) -> None:
    ops.print_status(
        {
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": True,
            "atrium_pids": [1234],
            "atrium_health": {"status": "ok"},
            "ollama_url": "http://127.0.0.1:11434",
            "ollama_running": True,
            "ollama_loaded_models": ["qwen4:latest"],
            "tailscale_installed": True,
            "tailscale_serve_url": "https://mac.tail.ts.net",
            "wired_limit_mb": "30720",
            "token_configured": True,
        }
    )
    out = capsys.readouterr().out
    assert "Atrium:    ON" in out
    assert "LLM:       ON" in out
    assert "qwen4:latest" in out
    assert "Tailscale: ON  (https://mac.tail.ts.net)" in out
    assert "token=configured" in out


def test_stack_up_orchestrates_llm_atrium_and_tailscale(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    calls: list[list[str]] = []

    def fake_call(cmd: list[str]) -> int:
        calls.append(cmd)
        return 0

    class FakeProc:
        pid = 4321

    with (
        patch.object(ops, "DATA_DIR", tmp_path / "data"),
        patch.object(ops, "PID_FILE", tmp_path / "data" / "atrium.pid"),
        patch.object(ops, "LOG_FILE", tmp_path / "data" / "atrium.log"),
        patch.object(ops, "find_llm_ctl", return_value="/usr/local/bin/llm-ctl"),
        patch.object(ops, "find_tailscale", return_value="/usr/local/bin/tailscale"),
        patch.object(ops, "_http_get_json", return_value=None),
        patch.object(ops, "_port_listener_pids", return_value=[]),
        patch.object(ops, "_tailscale_serve_url", return_value=None),
        patch.object(ops, "_wait_for_health", return_value={"status": "ok"}),
        patch.object(ops, "get_status", return_value={
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": True,
            "atrium_pids": [4321],
            "atrium_health": {"status": "ok"},
            "ollama_url": "http://127.0.0.1:11434",
            "ollama_running": True,
            "ollama_loaded_models": [],
            "tailscale_installed": True,
            "tailscale_serve_url": "https://mac.tail.ts.net",
            "wired_limit_mb": "30720",
            "token_configured": True,
        }),
        patch.object(ops.subprocess, "call", side_effect=fake_call),
        patch.object(ops.subprocess, "Popen", return_value=FakeProc()) as popen_mock,
    ):
        rc = ops.stack_up(profile="balanced", settings=cfg)

    assert rc == 0
    assert calls == [
        ["/usr/local/bin/llm-ctl", "on", "--profile", "balanced"],
        ["/usr/local/bin/tailscale", "serve", "--bg", "8000"],
    ]
    assert popen_mock.called
    assert (tmp_path / "data" / "atrium.pid").read_text().strip() == "4321"


def test_stack_down_turns_off_tailscale_atrium_and_llm(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    calls: list[list[str]] = []
    kills: list[tuple[int, int]] = []
    pid_file = tmp_path / "atrium.pid"
    pid_file.write_text("9999\n")

    with (
        patch.object(ops, "PID_FILE", pid_file),
        patch.object(ops, "find_llm_ctl", return_value="/usr/local/bin/llm-ctl"),
        patch.object(ops, "find_tailscale", return_value="/usr/local/bin/tailscale"),
        patch.object(ops, "_tailscale_serve_url", return_value="https://mac.tail.ts.net"),
        patch.object(ops, "_port_listener_pids", return_value=[9999]),
        patch.object(ops, "_read_pid_file", return_value=9999),
        patch.object(ops, "_wait_for_port_closed", return_value=True),
        patch.object(ops, "get_status", return_value={
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": False,
            "atrium_pids": [],
            "atrium_health": None,
            "ollama_url": "http://127.0.0.1:11434",
            "ollama_running": False,
            "ollama_loaded_models": [],
            "tailscale_installed": True,
            "tailscale_serve_url": None,
            "wired_limit_mb": "0",
            "token_configured": True,
        }),
        patch.object(ops.subprocess, "call", side_effect=lambda c: (calls.append(c), 0)[1]),
        patch.object(ops.os, "kill", side_effect=lambda pid, sig: kills.append((pid, sig))),
    ):
        rc = ops.stack_down(settings=cfg)

    assert rc == 0
    assert kills == [(9999, ops.signal.SIGTERM)]
    assert calls == [
        ["/usr/local/bin/tailscale", "serve", "--https=443", "off"],
        ["/usr/local/bin/llm-ctl", "off"],
    ]
    assert not pid_file.exists()


def test_stack_up_skips_llm_ctl_for_external_splash(tmp_path: Path, capsys) -> None:
    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
    )
    calls: list[list[str]] = []

    class FakeProc:
        pid = 5555

    with (
        patch.object(ops, "DATA_DIR", tmp_path / "data"),
        patch.object(ops, "PID_FILE", tmp_path / "data" / "atrium.pid"),
        patch.object(ops, "LOG_FILE", tmp_path / "data" / "atrium.log"),
        patch.object(ops, "find_llm_ctl", return_value="/usr/local/bin/llm-ctl"),
        patch.object(ops, "find_tailscale", return_value=None),
        patch.object(ops, "_http_get_json", return_value=None),
        patch.object(ops, "_port_listener_pids", return_value=[]),
        patch.object(ops, "_wait_for_health", return_value={"status": "ok"}),
        patch.object(ops, "get_status", return_value={
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": True,
            "atrium_pids": [5555],
            "atrium_health": {"status": "ok"},
            "llm_url": "http://127.0.0.1:8080",
            "llm_running": False,
            "llm_loaded_models": [],
            "llm_lifecycle": "external",
            "tailscale_installed": False,
            "tailscale_serve_url": None,
            "wired_limit_mb": "0",
            "token_configured": True,
        }),
        patch.object(ops.subprocess, "call", side_effect=lambda c: (calls.append(c), 0)[1]),
        patch.object(ops.subprocess, "Popen", return_value=FakeProc()),
    ):
        rc = ops.stack_up(settings=cfg)

    assert rc == 0
    assert calls == []
    err = capsys.readouterr().err
    assert "External LLM server" in err


def test_stack_down_skips_llm_ctl_for_external_splash(tmp_path: Path) -> None:
    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
    )
    calls: list[list[str]] = []

    with (
        patch.object(ops, "PID_FILE", tmp_path / "missing.pid"),
        patch.object(ops, "find_llm_ctl", return_value="/usr/local/bin/llm-ctl"),
        patch.object(ops, "find_tailscale", return_value=None),
        patch.object(ops, "_port_listener_pids", return_value=[]),
        patch.object(ops, "get_status", return_value={
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": False,
            "atrium_pids": [],
            "atrium_health": None,
            "llm_url": "http://127.0.0.1:8080",
            "llm_running": False,
            "llm_loaded_models": [],
            "llm_lifecycle": "external",
            "tailscale_installed": False,
            "tailscale_serve_url": None,
            "wired_limit_mb": "0",
            "token_configured": True,
        }),
        patch.object(ops.subprocess, "call", side_effect=lambda c: (calls.append(c), 0)[1]),
    ):
        rc = ops.stack_down(settings=cfg)

    assert rc == 0
    assert calls == []


def test_stack_up_and_down_manage_hearth(tmp_path: Path) -> None:
    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        llm_lifecycle="hearth",
    )
    up_calls: list[list[str]] = []
    down_calls: list[list[str]] = []

    class FakeProc:
        pid = 6666

    with (
        patch.object(ops, "DATA_DIR", tmp_path / "data"),
        patch.object(ops, "PID_FILE", tmp_path / "data" / "atrium.pid"),
        patch.object(ops, "LOG_FILE", tmp_path / "data" / "atrium.log"),
        patch.object(ops, "find_hearth", return_value="/usr/local/bin/hearth"),
        patch.object(ops, "find_tailscale", return_value=None),
        patch.object(ops, "_http_get_json", return_value=None),
        patch.object(ops, "_port_listener_pids", return_value=[]),
        patch.object(ops, "_wait_for_health", return_value={"status": "ok"}),
        patch.object(ops, "get_status", return_value={
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": True,
            "atrium_pids": [6666],
            "atrium_health": {"status": "ok"},
            "llm_url": "http://127.0.0.1:8080",
            "llm_running": True,
            "llm_loaded_models": ["local"],
            "llm_lifecycle": "hearth",
            "tailscale_installed": False,
            "tailscale_serve_url": None,
            "wired_limit_mb": "30720",
            "token_configured": True,
        }),
        patch.object(ops.subprocess, "call", side_effect=lambda c: (up_calls.append(c), 0)[1]),
        patch.object(ops.subprocess, "Popen", return_value=FakeProc()),
    ):
        assert ops.stack_up(profile="balanced", settings=cfg) == 0

    with (
        patch.object(ops, "PID_FILE", tmp_path / "missing.pid"),
        patch.object(ops, "find_hearth", return_value="/usr/local/bin/hearth"),
        patch.object(ops, "find_tailscale", return_value=None),
        patch.object(ops, "_port_listener_pids", return_value=[]),
        patch.object(ops, "get_status", return_value={
            "atrium_url": "http://127.0.0.1:8000",
            "atrium_running": False,
            "atrium_pids": [],
            "atrium_health": None,
            "llm_url": "http://127.0.0.1:8080",
            "llm_running": False,
            "llm_loaded_models": [],
            "llm_lifecycle": "hearth",
            "tailscale_installed": False,
            "tailscale_serve_url": None,
            "wired_limit_mb": "0",
            "token_configured": True,
        }),
        patch.object(ops.subprocess, "call", side_effect=lambda c: (down_calls.append(c), 0)[1]),
    ):
        assert ops.stack_down(settings=cfg) == 0

    assert up_calls == [["/usr/local/bin/hearth", "start", "--profile", "balanced"]]
    assert down_calls == [["/usr/local/bin/hearth", "stop"]]


def test_probe_llm_filters_splash_alias_and_sends_bearer(tmp_path: Path) -> None:
    cfg = make_settings(
        tmp_path,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:8080",
        llm_api_key="sk-test",
    )
    captured: dict = {}

    def fake_get(url: str, timeout: float = 2.0, headers: dict | None = None):
        captured["url"] = url
        captured["headers"] = headers
        return {
            "object": "list",
            "data": [
                {"id": "mlx-community/Qwen4-35B-A3B-4bit"},
                {"id": "local", "root": "mlx-community/Qwen4-35B-A3B-4bit"},
            ],
        }

    with patch.object(ops, "_http_get_json", side_effect=fake_get):
        result = ops._probe_llm(cfg)

    assert captured["url"] == "http://127.0.0.1:8080/v1/models"
    assert captured["headers"] == {"Authorization": "Bearer sk-test"}
    assert result["running"] is True
    assert result["available_count"] == 1
    assert result["models"] == ["mlx-community/Qwen4-35B-A3B-4bit"]
