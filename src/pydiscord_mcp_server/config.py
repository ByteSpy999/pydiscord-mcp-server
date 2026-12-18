"""Environment-only configuration; token values are never rendered in errors."""

import json
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import Snowflake

MIN_TOKEN_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    discord_token: SecretStr = Field(repr=False)
    discord_guild_id: Snowflake | None = None
    discord_allowed_guild_ids: list[Snowflake] | None = None
    discord_intent_message_content: bool = False
    discord_intent_members: bool = False
    discord_enable_dms: bool = False
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8085, ge=1, le=65535)
    mcp_allowed_hosts: list[str] = ["localhost:*", "127.0.0.1:*", "[::1]:*", "discord-mcp:8085"]
    mcp_allowed_origins: list[str] = []
    mcp_auth_token: SecretStr | None = None
    mcp_auth_rate_limit_per_minute: int = Field(default=120, ge=0, le=100_000)
    mcp_auth_max_failures: int = Field(default=10, ge=1, le=1_000)
    mcp_auth_failure_window_seconds: int = Field(default=300, ge=1, le=86_400)
    mcp_trusted_proxy_hops: int = Field(default=0, ge=0, le=8)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    discord_ready_timeout: float = Field(default=30, gt=0, le=300)
    discord_operation_timeout: float = Field(default=30, gt=0, le=300)
    discord_shutdown_timeout: float = Field(default=10, gt=0, le=60)

    # In-Discord chat interface. Off unless every piece is configured.
    chat_enabled: bool = False
    chat_allowed_user_ids: list[str] = []
    chat_provider: str = "groq"
    chat_model: str = "openai/gpt-oss-120b"
    chat_api_key: SecretStr | None = None
    chat_fallback_provider: str | None = None
    chat_fallback_model: str | None = None
    chat_fallback_api_key: SecretStr | None = None
    chat_base_url: str | None = None
    chat_provider_timeout: float = Field(default=45.0, gt=0, le=300)
    chat_rate_limit_per_minute: int = Field(default=0, ge=0, le=1_000)
    chat_rate_limit_per_hour: int = Field(default=0, ge=0, le=10_000)
    chat_max_tool_calls: int = Field(default=200, ge=0, le=500)
    chat_max_concurrent: int = Field(default=5, ge=1, le=50)
    chat_max_queue: int = Field(default=20, ge=0, le=500)
    chat_timeout_seconds: float = Field(default=600.0, gt=0, le=900)
    chat_allow_destructive: bool = False
    # Off by default: with the flag on, a destructive call runs immediately.
    chat_confirm_destructive: bool = False
    chat_confirm_ttl_seconds: float = Field(default=60.0, gt=0, le=600)
    chat_max_reply_chars: int = Field(default=1900, ge=100, le=1900)
    chat_system_prompt: str | None = None

    @field_validator("discord_token")
    @classmethod
    def token_not_blank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("DISCORD_TOKEN is required and must not be blank")
        return value

    @field_validator("mcp_auth_token", mode="before")
    @classmethod
    def blank_token_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("mcp_auth_token")
    @classmethod
    def token_is_strong(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        secret = value.get_secret_value().strip()
        if len(secret) < MIN_TOKEN_LENGTH:
            # The message never includes the value itself.
            raise ValueError(
                f"MCP_AUTH_TOKEN must be at least {MIN_TOKEN_LENGTH} characters; "
                "generate one with `pydiscord-mcp-token --show`"
            )
        return SecretStr(secret)

    @field_validator("chat_api_key", "chat_fallback_api_key", mode="before")
    @classmethod
    def blank_chat_key_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("chat_allowed_user_ids", mode="before")
    @classmethod
    def parse_allowed_user_ids(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, list):
                    return parsed
            return [part.strip() for part in text.split(",") if part.strip()]
        return value

    @field_validator(
        "chat_base_url",
        "chat_system_prompt",
        "chat_fallback_provider",
        "chat_fallback_model",
        mode="before",
    )
    @classmethod
    def blank_chat_text_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("discord_guild_id", mode="before")
    @classmethod
    def empty_default_guild(cls, value: object) -> object:
        return None if value == "" else value
