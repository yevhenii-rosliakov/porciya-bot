"""Application settings loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from datetime import time
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

RoastLevel = Literal["off", "soft", "spicy"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _default_resources_dir() -> Path:
    """Directory holding locales/, prompts/ and migrations/.

    In a source checkout that is the repository root; the Docker image sets RESOURCES_DIR.
    """
    env = os.environ.get("RESOURCES_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: SecretStr
    anthropic_api_key: SecretStr

    anthropic_model: str = "claude-sonnet-5-5"
    max_tokens: int = Field(default=800, ge=64)
    # Lower effort keeps the short review fast and within MAX_TOKENS.
    anthropic_effort: Effort = "low"
    # Server-side refusal fallback ("default" routing). Harmless on models without it.
    anthropic_fallbacks: bool = True
    # SDK-level retries with exponential backoff on 408/409/429/5xx and connection errors.
    anthropic_max_retries: int = Field(default=4, ge=0)
    anthropic_timeout_seconds: float = Field(default=90.0, gt=0)

    allowed_chat_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    allow_private: bool = False

    db_path: Path = Path("/data/porciya.db")
    timezone: str = "Europe/Warsaw"
    default_language: str = "uk"

    reminder_time: time = time(21, 0)
    recap_day: str = "sun"
    recap_time: time = time(20, 0)

    roast_default: RoastLevel = "spicy"
    meal_window_seconds: float = Field(default=60, gt=0)
    debounce_seconds: float = Field(default=5, gt=0)
    max_images_per_meal: int = Field(default=4, ge=1, le=10)
    rate_limit_per_hour: int = Field(default=20, ge=1)
    joke_history_size: int = Field(default=10, ge=0)
    # A daily summary posted before this local hour counts for the previous day.
    summary_cutoff_hour: int = Field(default=4, ge=0, le=12)

    log_level: str = "INFO"
    health_port: int = 8080

    resources_dir: Path = Field(default_factory=_default_resources_dir)

    @field_validator("allowed_chat_ids", mode="before")
    @classmethod
    def _split_ids(cls, v: object) -> object:
        if isinstance(v, str):
            return [int(p) for p in v.replace(";", ",").split(",") if p.strip()]
        if isinstance(v, int):
            return [v]
        return v

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"unknown TIMEZONE {v!r}") from e
        return v

    @field_validator("recap_day")
    @classmethod
    def _check_day(cls, v: str) -> str:
        v = v.strip().lower()[:3]
        if v not in _WEEKDAYS:
            raise ValueError(f"RECAP_DAY must be one of {', '.join(_WEEKDAYS)}")
        return v

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def db_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.db_path}"

    @property
    def sync_db_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    @property
    def locales_dir(self) -> Path:
        return self.resources_dir / "locales"

    @property
    def prompts_dir(self) -> Path:
        return self.resources_dir / "prompts"

    @property
    def migrations_dir(self) -> Path:
        return self.resources_dir / "migrations"
