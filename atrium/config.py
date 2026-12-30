"""Application configuration via pydantic-settings."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables (ATRIUM_*) and optional .env."""

    model_config = SettingsConfigDict(
        env_prefix="ATRIUM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    allow_non_loopback_bind: bool = False

    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "qwen4:latest"
    ollama_timeout_seconds: float = Field(default=120.0, gt=0)

    db_path: Path = Path("data/atrium.db")

    # Secret management: macOS Keychain first, explicit env/.env fallback second.
    keyring_service: str = "atrium"
    keyring_username: str = "api_token"
    keyring_enabled: bool = True
    api_token: str | None = None

    max_tool_iterations: int = Field(default=8, ge=1, le=32)
    default_system_prompt: str = (
        "You are Atrium, a private local-first personal AI assistant running on the user's Mac. "
        "Be concise, accurate, and use available tools when helpful."
    )
    log_level: str = "info"
    scheduler_enabled: bool = True
