"""SQLAlchemy ORM models. Datetimes are stored as naive UTC."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# In place of a user id on usage that is nobody's: the weekly recap.
NO_USER = 0


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    # Telegram user id.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    # Chat where the user was last seen posting a meal.
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    first_name: Mapped[str] = mapped_column(String(256), default="")
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Self-described profile, given to Claude as context for reviews and chat.
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height_cm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # "male" | "female": needed for the BMR formula (Mifflin-St Jeor).
    sex: Mapped[str | None] = mapped_column(String(8), nullable=True)
    activity: Mapped[str | None] = mapped_column(String(500), nullable=True)
    about: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Read by Claude off ``activity``/``about`` whenever they change (see profile.targets):
    # the activity factor counting only work and daily movement, the one that also counts
    # regular training, and the weight goal ("lose" | "gain" | "maintain").
    activity_factor_work: Mapped[float | None] = mapped_column(Float, nullable=True)
    activity_factor_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    goal: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Also read off ``about``: "none" | "pregnant" | "breastfeeding" | "medical". Anything
    # but "none" turns off the deficit and the protein upsell. NULL = not read yet.
    special_condition: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Shown in the evening digest and the weekly recap (/remind on, /remind off).
    reminders: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    # IANA name (/tz) for this person's day boundaries; NULL: the bot's TIMEZONE.
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Meal(Base):
    __tablename__ = "meals"
    __table_args__ = (
        Index("ix_meals_user_eaten", "user_id", "eaten_at"),
        Index("ix_meals_chat_eaten", "chat_id", "eaten_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    # First photo message of the meal.
    message_id: Mapped[int] = mapped_column(BigInteger)
    # All photo message ids, comma-separated (used by /review to find the meal).
    source_message_ids: Mapped[str] = mapped_column(String(256), default="")
    # The bot's review message, so a revision can edit it.
    reply_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    eaten_at: Mapped[datetime] = mapped_column(DateTime)
    # When it was posted, if that isn't ``eaten_at`` (a meal logged for yesterday). NULL:
    # the same moment.
    logged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dish: Mapped[str] = mapped_column(String(256), default="")
    kcal: Mapped[int] = mapped_column(Integer, default=0)
    protein_g: Mapped[int] = mapped_column(Integer, default=0)
    fat_g: Mapped[int] = mapped_column(Integer, default=0)
    carbs_g: Mapped[int] = mapped_column(Integer, default=0)
    # Ethanol in grams (7 kcal/g): without it a beer's kcal can't match protein/fat/carbs.
    alcohol_g: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    fiber_g: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # "main" | "snack" | "drink" | "dessert": each is scored on its own scale. NULL for
    # meals stored before the type existed.
    meal_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # "screenshot" | "text_log" (app entry pasted as text) | "menu" |
    # "estimate" (photo) | "text" (described in words, /eat)
    macros_source: Mapped[str] = mapped_column(String(16), default="estimate")
    # Claude's own estimate from the photo, kept even when the numbers came from a
    # screenshot, to see how far logged numbers drift from what's on the plate.
    estimated_kcal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    health_score: Mapped[int] = mapped_column(Integer, default=5)
    is_junk: Mapped[bool] = mapped_column(Boolean, default=False)
    kind: Mapped[str] = mapped_column(String(16), default="meal")


class DailySummary(Base):
    __tablename__ = "daily_summaries"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    kcal: Mapped[int] = mapped_column(Integer, default=0)
    protein_g: Mapped[int] = mapped_column(Integer, default=0)
    fat_g: Mapped[int] = mapped_column(Integer, default=0)
    carbs_g: Mapped[int] = mapped_column(Integer, default=0)
    # Fibre, when the day screenshot shows it (0 otherwise: the meals' sum is used).
    fiber_g: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Calories burned by exercise, when the day screenshot shows them.
    burned_kcal: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(16), default="screenshot")
    # Entries logged after this moment are added on top of the summary. NULL (rows from
    # before the column existed): the summary overrides the whole day.
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Where it was posted and the bot's reply, so /undo can find it (as for meals).
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_message_ids: Mapped[str] = mapped_column(String(256), default="", server_default="")
    reply_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class Activity(Base):
    """A workout (gym, cardio, ...) read off a fitness or calorie-app screenshot."""

    __tablename__ = "activities"
    __table_args__ = (Index("ix_activities_user_done", "user_id", "done_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    source_message_ids: Mapped[str] = mapped_column(String(256), default="")
    reply_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    done_at: Mapped[datetime] = mapped_column(DateTime)
    # As for meals: when it was posted, if that isn't ``done_at``.
    logged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    description: Mapped[str] = mapped_column(String(256), default="")
    minutes: Mapped[int] = mapped_column(Integer, default=0)
    kcal_burned: Mapped[int] = mapped_column(Integer, default=0)


class Joke(Base):
    __tablename__ = "jokes"
    __table_args__ = (Index("ix_jokes_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WeightEntry(Base):
    __tablename__ = "weights"
    __table_args__ = (Index("ix_weights_user_recorded", "user_id", "recorded_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    kg: Mapped[float] = mapped_column(Float)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ChatAnnouncement(Base):
    """Last changelog version announced in each chat (so "what's new" is sent once)."""

    __tablename__ = "chat_announcements"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    version: Mapped[str] = mapped_column(String(32))
    announced_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ScheduledPost(Base):
    """The last day each scheduled post was handled for (posted, or found nothing to post)."""

    __tablename__ = "scheduled_posts"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    # "digest" | "recap"
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    handled_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UsageEvent(Base):
    """One paid analysis (a meal or a chat reply): backs the per-user hourly limit and the
    daily cap, so neither resets when the bot restarts. Pruned after a couple of days."""

    __tablename__ = "usage_events"
    __table_args__ = (
        Index("ix_usage_user_kind_at", "user_id", "kind", "created_at"),
        Index("ix_usage_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    # "meal" | "chat" | "meal_rev" (a meal re-analysed after a follow-up photo) | "recap"
    kind: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LLMCall(Base):
    """One Claude call with its tokens and cost, for the admin reports. Kept for good, unlike
    ``UsageEvent``, and even after /forgetme. After a refusal fallback each model's attempt
    has its own row."""

    __tablename__ = "llm_calls"
    __table_args__ = (
        Index("ix_llm_calls_at", "created_at"),
        Index("ix_llm_calls_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # ``NO_USER`` for the bot's own calls. No foreign key: people who only chat have no row
    # in ``users``, and /forgetme deletes that row.
    user_id: Mapped[int] = mapped_column(BigInteger)
    # First name and @username at the time of the call, kept here for the same reason.
    user_name: Mapped[str | None] = mapped_column(String(330), nullable=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    task: Mapped[str] = mapped_column(String(32))
    # The model that ran, not the one asked for.
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Estimated at the prices of the day (pricing.py). NULL: the model's price isn't known.
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Set when the call failed; it has no tokens then.
    error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
