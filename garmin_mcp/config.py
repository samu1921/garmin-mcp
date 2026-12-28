"""Runtime configuration loaded from environment variables (and an optional .env file).

This module is part of the frozen contract (see CONTRACTS.md). Field names map 1:1 to
upper-case environment variables, e.g. ``mcp_bearer_token`` <- ``MCP_BEARER_TOKEN``.
"""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_BEARER_TOKEN_LENGTH = 32
MIN_DISTINCT_CHARS = 10


class Settings(BaseSettings):
    """Server settings. The server refuses to start without a strong bearer token."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Shared secret clients must send as ``Authorization: Bearer <token>``.
    mcp_bearer_token: SecretStr = Field(..., description="Static bearer token (>= 32 chars)")
    # Directory holding ``garmin_tokens.json`` produced by scripts/garmin_login.py.
    garmin_token_dir: Path = Path("/data/tokens")
    # SQLite file used by the response cache.
    cache_db_path: Path = Path("/data/cache/garmin-cache.sqlite3")
    # IANA timezone used to interpret "today" and date parameters.
    tz: str = "Europe/Berlin"
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8000
    # Maximum inclusive length (in days) of any date range parameter.
    max_range_days: int = Field(default=90, ge=1, le=366)
    # Register the tools that create, schedule and delete workouts in Garmin Connect.
    garmin_write_enabled: bool = False
    # Development/testing: serve FakeGarminSource fixtures instead of Garmin Connect.
    garmin_fake: bool = False
    # Fixture directory for the fake source (defaults to ./tests/fixtures).
    garmin_fake_dir: Path | None = None

    @field_validator("mcp_bearer_token")
    @classmethod
    def _token_strength(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if (
            len(raw) < MIN_BEARER_TOKEN_LENGTH
            or raw != raw.strip()
            or len(set(raw)) < MIN_DISTINCT_CHARS
        ):
            raise ValueError(
                f"MCP_BEARER_TOKEN must be at least {MIN_BEARER_TOKEN_LENGTH} random characters "
                f"(>= {MIN_DISTINCT_CHARS} distinct, no surrounding whitespace) - generate one "
                "with: openssl rand -hex 32"
            )
        return value

    @field_validator("tz")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @field_validator("log_level")
    @classmethod
    def _valid_log_level(cls, value: str) -> str:
        upper = value.upper()
        if upper not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"Invalid LOG_LEVEL: {value!r}")
        return upper

    @property
    def zoneinfo(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    def today(self) -> date:
        """Current calendar date in the configured timezone."""
        return datetime.now(self.zoneinfo).date()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings (raises ValidationError if misconfigured)."""
    return Settings()  # type: ignore[call-arg]
