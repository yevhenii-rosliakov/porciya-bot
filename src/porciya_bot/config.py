"""Application settings loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .clock import DayClock

Effort = Literal["low", "medium", "high", "xhigh", "max"]
Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
# In the order of ``date.weekday()``.
WEEKDAYS: tuple[str, ...] = get_args(Weekday)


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

    # Model per task (see llm.Task). Cheap, mechanical work goes to Haiku; reasoning about
    # the plate and the day, in the roasting persona, goes to Sonnet.
    model_classify: str = "claude-haiku-5-5"
    model_extract: str = "claude-haiku-5-5"
    # Retried once with this model when extraction is invalid or below the confidence bar.
    model_extract_fallback: str = "claude-sonnet-5-6"
    model_review: str = "claude-sonnet-5-6"
    model_summary: str = "claude-sonnet-5-6"
    # Comments on a workout screenshot (gym, cardio) in the persona.
    model_activity: str = "claude-sonnet-5-6"
    # Chat replies and meme reactions: tone and humor matter, so Sonnet, not Haiku.
    model_reply: str = "claude-sonnet-5-6"
    # A reply to a meal's review: decides whether it corrects the meal and recomputes it.
    model_correct: str = "claude-sonnet-5-6"
    # Reads activity factors and the weight goal off /activity and /about (rare, small).
    model_profile: str = "claude-haiku-5-5"
    extract_min_confidence: float = Field(default=0.7, ge=0, le=1)

    # Output cap for review, summary and reply calls (classify/extract use a small fixed cap).
    max_tokens: int = Field(default=4000, ge=64)
    # Effort for review, summary and reply. Classify/extract always run at "low".
    anthropic_effort: Effort = "medium"
    # Server-side refusal fallback ("default" routing), sent only to models that support it.
    anthropic_fallbacks: bool = True
    # SDK-level retries with exponential backoff on 408/409/429/5xx and connection errors.
    anthropic_max_retries: int = Field(default=4, ge=0)
    anthropic_timeout_seconds: float = Field(default=90.0, gt=0)

    allowed_chat_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    allow_private: bool = False
    # Telegram user ids that may use /admin, in a private chat even without ALLOW_PRIVATE.
    admin_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    db_path: Path = Path("/data/porciya.db")
    timezone: str = "Europe/Warsaw"
    default_language: str = "uk"

    meal_window_seconds: float = Field(default=60, gt=0)
    debounce_seconds: float = Field(default=5, gt=0)
    # A meal posted within this many minutes of the user's previous one is shown to the
    # reviewer, which decides whether it is the same meal resent with corrections.
    resend_window_minutes: int = Field(default=120, ge=0)
    max_images_per_meal: int = Field(default=4, ge=1, le=10)
    rate_limit_per_hour: int = Field(default=20, ge=1)
    # Paid analyses (meals + chat replies) for the whole bot per local day; 0 = no cap.
    daily_analysis_cap: int = Field(default=500, ge=0)
    # /undo without a reply removes the user's last entry from at most this many hours ago.
    undo_window_hours: int = Field(default=24, ge=1)
    joke_history_size: int = Field(default=10, ge=0)
    # The local hour a new day starts at, for everything (meals, workouts, /today, /week,
    # targets, day summaries): before it, it's still yesterday. The name is historical.
    summary_cutoff_hour: int = Field(default=4, ge=0, le=12)
    # Share of workout kcal added to the day's calorie budget. Watches and apps overstate
    # burned calories by 30–90%, so by default only half is eaten back.
    workout_eatback: float = Field(default=0.5, ge=0, le=1)

    # Posts the bot makes on its own in every allowed group (see scheduler.py), in
    # ``timezone``: the evening digest and, on one day of the week, the recap instead.
    evening_digest_enabled: bool = True
    evening_digest_hour: int = Field(default=21, ge=0, le=23)
    weekly_recap_enabled: bool = True
    weekly_recap_weekday: Weekday = "sunday"

    log_level: str = "INFO"
    health_port: int = 8080

    resources_dir: Path = Field(default_factory=_default_resources_dir)

    @field_validator("allowed_chat_ids", "admin_user_ids", mode="before")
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

    @field_validator("weekly_recap_weekday", mode="before")
    @classmethod
    def _lower(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @cached_property
    def clock(self) -> DayClock:
        return DayClock(self.tz, self.summary_cutoff_hour)

    def clock_for(self, timezone: str | None) -> DayClock:
        """The clock of a user with their own /tz; the bot's without one."""
        if not timezone:
            return self.clock
        try:
            return DayClock(ZoneInfo(timezone), self.summary_cutoff_hour)
        except ZoneInfoNotFoundError, ValueError, OSError:
            return self.clock  # a zone this system's tzdata doesn't have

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

    @property
    def changelog_path(self) -> Path:
        return self.resources_dir / "changelog.yaml"
