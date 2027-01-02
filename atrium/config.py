"""Application configuration via pydantic-settings."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = _PROJECT_ROOT / "data" / "atrium.db"


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables (ATRIUM_*) and optional .env."""

    model_config = SettingsConfigDict(
        env_prefix="ATRIUM_",
        env_file=_PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    allow_non_loopback_bind: bool = False

    # Generic OpenAI-compatible LLM backend settings (Splash, Ollama, or remote Mac Studio).
    llm_provider: Literal["auto", "openai", "ollama"] = "auto"
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_timeout_seconds: float | None = Field(default=None, gt=0)
    llm_max_concurrency: int = Field(default=1, ge=1, le=32)
    llm_lifecycle: Literal["auto", "hearth", "llm-ctl", "external"] = "auto"

    # Optional dedicated endpoint for fast background jobs (e.g. Qwen3.5-4B mail triage).
    fast_llm_provider: Literal["auto", "openai", "ollama"] = "auto"
    fast_llm_base_url: str | None = None
    fast_llm_api_key: str | None = None

    # Legacy Ollama settings (kept as backward-compatible defaults and fallbacks).
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "muse-glimmer:30b-mlx"
    fast_model: str = "gemma4:e4b"
    fast_model_think: bool = False
    fast_model_num_ctx: int = Field(default=4096, ge=512, le=65536)
    ollama_timeout_seconds: float = Field(default=120.0, gt=0)

    @property
    def effective_llm_base_url(self) -> str:
        """Return the configured LLM base URL without a trailing slash."""
        raw = (self.llm_base_url or "").strip() or self.ollama_url
        return raw.rstrip("/")

    @property
    def effective_llm_timeout_seconds(self) -> float:
        """Return the configured request timeout in seconds."""
        if self.llm_timeout_seconds is not None:
            return self.llm_timeout_seconds
        return self.ollama_timeout_seconds

    @property
    def effective_llm_provider(self) -> Literal["openai", "ollama"]:
        """Resolve the LLM provider, inferring Ollama only on default port 11434."""
        if self.llm_provider != "auto":
            return self.llm_provider
        parsed = urlparse(self.effective_llm_base_url)
        return "ollama" if parsed.port == 11434 else "openai"

    @property
    def effective_fast_llm_base_url(self) -> str:
        """Return the fast-job LLM base URL, falling back to the primary endpoint."""
        raw = (self.fast_llm_base_url or "").strip()
        if raw:
            return raw.rstrip("/")
        return self.effective_llm_base_url

    @property
    def effective_fast_llm_provider(self) -> Literal["openai", "ollama"]:
        """Resolve the fast-job LLM provider, inferring Ollama on port 11434."""
        if not (self.fast_llm_base_url or "").strip() and self.fast_llm_provider == "auto":
            return self.effective_llm_provider
        if self.fast_llm_provider != "auto":
            return self.fast_llm_provider
        parsed = urlparse(self.effective_fast_llm_base_url)
        return "ollama" if parsed.port == 11434 else "openai"

    @property
    def has_separate_fast_llm(self) -> bool:
        """Return True when fast jobs use a different endpoint or provider than primary chat."""
        if not (self.fast_llm_base_url or "").strip():
            return False
        return (
            self.effective_fast_llm_base_url != self.effective_llm_base_url
            or self.effective_fast_llm_provider != self.effective_llm_provider
            or (self.fast_llm_api_key is not None and self.fast_llm_api_key != self.llm_api_key)
        )

    db_path: Path = _DEFAULT_DB_PATH

    # Secret management: 1Password (`op`) by default, `env` for hermetic pytest/offline dev.
    secrets_backend: Literal["op", "env"] = "op"
    op_vault: str = "Atrium"
    op_api_token_ref: str = "op://Atrium/Atrium API/token"
    op_ms_client_id_ref: str = "op://Atrium/Microsoft Entra/client_id"

    # Legacy Phase 1 keyring fallback settings (retained for backwards compatibility).
    keyring_service: str = "atrium"
    keyring_username: str = "api_token"
    keyring_enabled: bool = True
    api_token: str | None = None

    # Multi-user identity, Passkeys (WebAuthn), and HttpOnly session cookies
    admin_email: str = "admin@example.com"
    admin_display_name: str = "Admin"
    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "Atrium"
    webauthn_origins: str = "http://127.0.0.1:8000,http://localhost:8000"
    session_cookie_name: str = "atrium_session"
    session_ttl_days: int = Field(default=30, ge=1, le=365)
    session_cookie_secure: bool = True
    invite_ttl_minutes: int = Field(default=15, ge=1, le=1440)
    webauthn_challenge_ttl_seconds: int = Field(default=300, ge=30, le=900)

    # Optional Tailscale Serve identity header trust for /v1/* & /health (never /mcp).
    # Only honored when arriving over loopback from `tailscale serve` without an Authorization header.
    tailscale_auth_enabled: bool = False
    tailscale_allowed_logins: str = ""

    # MCP server
    mcp_enabled: bool = True

    # Mail pillar (attention-first sorting, safe archiving & reply drafting — never sends/deletes)
    mail_enabled: bool = True
    mail_sync_interval_seconds: float = Field(default=600.0, ge=0.0)
    mail_draft_watcher_interval_seconds: float = Field(default=120.0, ge=0.0)
    mail_lookback_days: int = Field(default=7, ge=1, le=90)
    mail_max_messages_per_run: int = Field(default=30, ge=1, le=200)
    mail_max_body_chars: int = Field(default=1500, ge=200, le=20000)
    mail_filing_mode: Literal["shadow", "label_only", "auto_file"] = "shadow"
    mail_min_confidence: float = Field(default=0.80, ge=0.5, le=1.0)
    mail_smart_escalation_confidence: float = Field(default=0.85, ge=0.5, le=1.0)
    mail_otp_expiry_minutes: int = Field(default=15, ge=1, le=1440)
    mail_label_prefix: str = "Atrium"
    mail_layout: Literal["atrium", "minimal"] = "atrium"
    mail_draft_folder_name: str = "Atrium/Draft"
    mail_flag_min_urgency: int = Field(default=4, ge=1, le=6)
    mail_nested_outlook_folders: bool = True
    mail_auto_learn_moves: bool = True
    mail_auto_draft_enabled: bool = True
    mail_contacts_sync_hours: float = Field(default=24.0, ge=1.0, le=168.0)
    mail_body_retention_days: int = Field(default=30, ge=1, le=365)
    audit_retention_days: int = Field(default=90, ge=1, le=3650)
    draft_model: str | None = None
    mail_style_path: Path = Path("data/mail_style.md")

    # Tasks pillar (provider-agnostic task sync & reversible writes; never permanently deletes)
    tasks_enabled: bool = True
    tasks_sync_interval_seconds: float = Field(default=300.0, ge=0.0)
    tasks_default_timezone: str = "UTC"
    tasks_api_timeout_seconds: float = Field(default=15.0, gt=0)

    max_tool_iterations: int = Field(default=8, ge=1, le=32)
    default_system_prompt: str = (
        "You are Atrium, a private local-first personal AI assistant running on the user's Mac. "
        "Be concise, accurate, and use available tools when helpful."
    )
    log_level: str = "info"
    scheduler_enabled: bool = True
