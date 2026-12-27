"""Database engine setup and small repository helpers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime

from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .models import (
    NO_USER,
    Activity,
    ChatAnnouncement,
    DailySummary,
    Joke,
    LLMCall,
    Meal,
    ScheduledPost,
    UsageEvent,
    User,
    WeightEntry,
    utcnow,
)

JOKES_KEEP_PER_USER = 50


class Database:
    def __init__(self, url: str) -> None:
        self.engine = create_async_engine(url)

        @event.listens_for(self.engine.sync_engine, "connect")
        def _pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()

        self._sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self._sessionmaker() as s:
            yield s

    async def ping(self) -> bool:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True

    async def dispose(self) -> None:
        await self.engine.dispose()


# --- users ---------------------------------------------------------------------------------


async def get_user(session: AsyncSession, user_id: int) -> User | None:
    return await session.get(User, user_id)


async def upsert_user(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: int,
    first_name: str,
    username: str | None,
) -> User:
    user = await session.get(User, user_id)
    if user is None:
        user = User(
            id=user_id,
            chat_id=chat_id,
            first_name=first_name or "",
            username=username,
        )
        session.add(user)
    else:
        user.chat_id = chat_id
        user.first_name = first_name or user.first_name
        user.username = username
    await session.flush()
    return user


async def forget_user(session: AsyncSession, user_id: int) -> bool:
    # What was spent stays in the totals, but no longer says on whom. Before the check:
    # people who only chat have calls and no row in ``users``.
    await session.execute(
        update(LLMCall).where(LLMCall.user_id == user_id).values(user_id=NO_USER, chat_id=None)
    )
    user = await session.get(User, user_id)
    if user is None:
        return False
    for model in (Meal, Activity, DailySummary, Joke, WeightEntry, UsageEvent):
        await session.execute(delete(model).where(model.user_id == user_id))
    await session.delete(user)
    await session.flush()
    return True


# --- meals ---------------------------------------------------------------------------------


async def add_meal(session: AsyncSession, meal: Meal) -> Meal:
    session.add(meal)
    await session.flush()
    return meal


async def delete_meal(session: AsyncSession, meal_id: int) -> None:
    await session.execute(delete(Meal).where(Meal.id == meal_id))


async def latest_meal(
    session: AsyncSession,
    user_id: int,
    since_utc: datetime,
    *,
    exclude_id: int | None = None,
) -> Meal | None:
    """The user's most recent meal eaten at or after ``since_utc``."""
    stmt = select(Meal).where(
        Meal.user_id == user_id, Meal.kind == "meal", Meal.eaten_at >= since_utc
    )
    if exclude_id is not None:
        stmt = stmt.where(Meal.id != exclude_id)
    return await session.scalar(stmt.order_by(Meal.eaten_at.desc(), Meal.id.desc()).limit(1))


async def meals_between(
    session: AsyncSession,
    start_utc: datetime,
    end_utc: datetime,
    *,
    user_id: int | None = None,
    chat_id: int | None = None,
) -> list[Meal]:
    stmt = select(Meal).where(Meal.eaten_at >= start_utc, Meal.eaten_at < end_utc)
    if user_id is not None:
        stmt = stmt.where(Meal.user_id == user_id)
    if chat_id is not None:
        stmt = stmt.where(Meal.chat_id == chat_id)
    return list((await session.execute(stmt.order_by(Meal.eaten_at))).scalars())


def _has_message(column, message_id: int):
    """``column`` (comma-separated ids) contains ``message_id``."""
    mid = str(message_id)
    return (
        (column == mid)
        | column.startswith(mid + ",")
        | column.endswith("," + mid)
        | column.contains("," + mid + ",")
    )


type Entry = Meal | Activity | DailySummary


async def entry_for_message(session: AsyncSession, chat_id: int, message_id: int) -> Entry | None:
    """The meal, workout or day summary a message belongs to: the bot's reply about it, or
    one of the user's own photo/text messages."""
    for model in (Meal, Activity, DailySummary):
        row = await session.scalar(
            select(model)
            .where(
                model.chat_id == chat_id,
                (model.reply_message_id == message_id)
                | _has_message(model.source_message_ids, message_id),
            )
            .limit(1)
        )
        if row is not None:
            return row
    return None


async def latest_entry(
    session: AsyncSession, user_id: int, chat_id: int, since_utc: datetime
) -> Entry | None:
    """The meal, workout or day summary the user logged last in this chat, if that was at
    or after ``since_utc``."""
    meal_logged = func.coalesce(Meal.logged_at, Meal.eaten_at)
    workout_logged = func.coalesce(Activity.logged_at, Activity.done_at)
    meal = await session.scalar(
        select(Meal)
        .where(Meal.user_id == user_id, Meal.chat_id == chat_id, meal_logged >= since_utc)
        .order_by(meal_logged.desc(), Meal.id.desc())
        .limit(1)
    )
    workout = await session.scalar(
        select(Activity)
        .where(
            Activity.user_id == user_id,
            Activity.chat_id == chat_id,
            workout_logged >= since_utc,
        )
        .order_by(workout_logged.desc(), Activity.id.desc())
        .limit(1)
    )
    summary = await session.scalar(
        select(DailySummary)
        .where(
            DailySummary.user_id == user_id,
            DailySummary.chat_id == chat_id,
            DailySummary.recorded_at >= since_utc,
        )
        .order_by(DailySummary.recorded_at.desc())
        .limit(1)
    )
    found: list[tuple[datetime, Entry]] = []
    if meal is not None:
        found.append((meal.logged_at or meal.eaten_at, meal))
    if workout is not None:
        found.append((workout.logged_at or workout.done_at, workout))
    if summary is not None and summary.recorded_at is not None:
        found.append((summary.recorded_at, summary))
    return max(found, key=lambda f: f[0])[1] if found else None


async def logged_in_chat(
    session: AsyncSession, chat_id: int, since_utc: datetime
) -> dict[int, datetime]:
    """Everyone with a meal, workout or day summary in this chat since ``since_utc``, by
    user id, with the time of their newest one."""
    newest: dict[int, datetime] = {}
    for model, moment in (
        (Meal, Meal.eaten_at),
        (Activity, Activity.done_at),
        (DailySummary, DailySummary.recorded_at),
    ):
        rows = await session.execute(
            select(model.user_id, func.max(moment))
            .where(model.chat_id == chat_id, moment >= since_utc)
            .group_by(model.user_id)
        )
        for user_id, at in rows:
            newest[user_id] = max(at, newest.get(user_id, at))
    return newest


# --- activities ----------------------------------------------------------------------------


async def add_activity(session: AsyncSession, activity: Activity) -> Activity:
    session.add(activity)
    await session.flush()
    return activity


async def delete_activity(session: AsyncSession, activity_id: int) -> None:
    await session.execute(delete(Activity).where(Activity.id == activity_id))


async def activities_between(
    session: AsyncSession, start_utc: datetime, end_utc: datetime, *, user_id: int
) -> list[Activity]:
    stmt = select(Activity).where(
        Activity.user_id == user_id, Activity.done_at >= start_utc, Activity.done_at < end_utc
    )
    return list((await session.execute(stmt.order_by(Activity.done_at))).scalars())


# --- daily summaries -----------------------------------------------------------------------


async def upsert_daily_summary(
    session: AsyncSession,
    *,
    user_id: int,
    day: date,
    kcal: int,
    protein_g: int,
    fat_g: int,
    carbs_g: int,
    burned_kcal: int = 0,
    fiber_g: int = 0,
    source: str = "screenshot",
    recorded_at: datetime | None = None,
    chat_id: int | None = None,
    source_message_ids: str = "",
) -> DailySummary:
    """Save the day's summary, replacing an earlier one. ``recorded_at`` defaults to now."""
    row = await session.get(DailySummary, (user_id, day))
    if row is None:
        row = DailySummary(user_id=user_id, date=day)
        session.add(row)
    row.kcal, row.protein_g, row.fat_g, row.carbs_g = kcal, protein_g, fat_g, carbs_g
    row.burned_kcal = burned_kcal
    row.fiber_g = fiber_g
    row.source = source
    row.recorded_at = recorded_at or utcnow()
    row.chat_id = chat_id
    row.source_message_ids = source_message_ids
    row.reply_message_id = None  # the reply about the replaced summary isn't this one's
    await session.flush()
    return row


async def delete_daily_summary(session: AsyncSession, user_id: int, day: date) -> None:
    await session.execute(
        delete(DailySummary).where(DailySummary.user_id == user_id, DailySummary.date == day)
    )


async def summaries_between(
    session: AsyncSession, user_id: int, first: date, last: date
) -> list[DailySummary]:
    """A user's day summaries for local days ``first``..``last`` (inclusive)."""
    stmt = select(DailySummary).where(
        DailySummary.user_id == user_id, DailySummary.date >= first, DailySummary.date <= last
    )
    return list((await session.execute(stmt)).scalars())


# --- jokes ---------------------------------------------------------------------------------


async def recent_jokes(session: AsyncSession, user_id: int, limit: int) -> list[str]:
    if limit <= 0:
        return []
    stmt = (
        select(Joke.text)
        .where(Joke.user_id == user_id)
        .order_by(Joke.created_at.desc(), Joke.id.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def add_joke(session: AsyncSession, user_id: int, joke: str) -> None:
    joke = joke.strip()
    if not joke:
        return
    session.add(Joke(user_id=user_id, text=joke[:500]))
    await session.flush()
    count = await session.scalar(select(func.count()).where(Joke.user_id == user_id))
    if count and count > JOKES_KEEP_PER_USER:
        old_ids = (
            select(Joke.id)
            .where(Joke.user_id == user_id)
            .order_by(Joke.created_at.desc(), Joke.id.desc())
            .offset(JOKES_KEEP_PER_USER)
        )
        await session.execute(delete(Joke).where(Joke.id.in_(old_ids)))


# --- weights -------------------------------------------------------------------------------


async def add_weight(
    session: AsyncSession, user_id: int, kg: float, *, recorded_at: datetime | None = None
) -> WeightEntry:
    row = WeightEntry(user_id=user_id, kg=kg, recorded_at=recorded_at or utcnow())
    session.add(row)
    await session.flush()
    return row


async def delete_weight(session: AsyncSession, entry: WeightEntry) -> None:
    await session.delete(entry)
    await session.flush()


async def weights(session: AsyncSession, user_id: int) -> list[WeightEntry]:
    """All weigh-ins of a user, oldest first (a handful per user, so no paging)."""
    stmt = (
        select(WeightEntry)
        .where(WeightEntry.user_id == user_id)
        .order_by(WeightEntry.recorded_at, WeightEntry.id)
    )
    return list((await session.execute(stmt)).scalars())


# --- scheduled posts ----------------------------------------------------------------------


async def last_scheduled_day(session: AsyncSession, chat_id: int, kind: str) -> date | None:
    row = await session.get(ScheduledPost, (chat_id, kind))
    return row.day if row else None


async def set_scheduled_day(session: AsyncSession, chat_id: int, kind: str, day: date) -> None:
    row = await session.get(ScheduledPost, (chat_id, kind))
    if row is None:
        session.add(ScheduledPost(chat_id=chat_id, kind=kind, day=day))
    else:
        row.day = day
        row.handled_at = utcnow()
    await session.flush()


# --- changelog announcements ---------------------------------------------------------------


async def announced_version(session: AsyncSession, chat_id: int) -> str | None:
    row = await session.get(ChatAnnouncement, chat_id)
    return row.version if row else None


async def set_announced_version(session: AsyncSession, chat_id: int, version: str) -> None:
    row = await session.get(ChatAnnouncement, chat_id)
    if row is None:
        session.add(ChatAnnouncement(chat_id=chat_id, version=version))
    else:
        row.version = version
        row.announced_at = utcnow()
    await session.flush()
