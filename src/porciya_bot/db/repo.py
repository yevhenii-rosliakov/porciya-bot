"""Database engine setup and small repository helpers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime

from sqlalchemy import delete, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .models import DailySummary, JobRun, Joke, Meal, User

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
    roast_default: str,
) -> User:
    user = await session.get(User, user_id)
    if user is None:
        user = User(
            id=user_id,
            chat_id=chat_id,
            first_name=first_name or "",
            username=username,
            roast_level=roast_default,
        )
        session.add(user)
    else:
        user.chat_id = chat_id
        user.first_name = first_name or user.first_name
        user.username = username
    await session.flush()
    return user


async def forget_user(session: AsyncSession, user_id: int) -> bool:
    user = await session.get(User, user_id)
    if user is None:
        return False
    for model in (Meal, DailySummary, Joke):
        await session.execute(delete(model).where(model.user_id == user_id))
    await session.delete(user)
    await session.flush()
    return True


# --- meals ---------------------------------------------------------------------------------


async def add_meal(session: AsyncSession, meal: Meal) -> Meal:
    session.add(meal)
    await session.flush()
    return meal


async def find_meal_by_message(session: AsyncSession, chat_id: int, message_id: int) -> Meal | None:
    needle = f"%,{message_id},%"
    stmt = (
        select(Meal)
        .where(Meal.chat_id == chat_id)
        .where(("," + Meal.source_message_ids + ",").like(needle))
        .order_by(Meal.id.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def delete_meal(session: AsyncSession, meal_id: int) -> None:
    await session.execute(delete(Meal).where(Meal.id == meal_id))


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
    source: str = "screenshot",
) -> DailySummary:
    row = await session.get(DailySummary, (user_id, day))
    if row is None:
        row = DailySummary(user_id=user_id, date=day)
        session.add(row)
    row.kcal, row.protein_g, row.fat_g, row.carbs_g = kcal, protein_g, fat_g, carbs_g
    row.source = source
    await session.flush()
    return row


async def summaries_between(
    session: AsyncSession, start: date, end_inclusive: date, user_ids: list[int] | None = None
) -> list[DailySummary]:
    stmt = select(DailySummary).where(
        DailySummary.date >= start, DailySummary.date <= end_inclusive
    )
    if user_ids is not None:
        stmt = stmt.where(DailySummary.user_id.in_(user_ids))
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


# --- job runs ------------------------------------------------------------------------------


async def job_last_sent(session: AsyncSession, job: str, chat_id: int) -> date | None:
    row = await session.get(JobRun, (job, chat_id))
    return row.last_sent_date if row else None


async def mark_job_sent(session: AsyncSession, job: str, chat_id: int, day: date) -> None:
    row = await session.get(JobRun, (job, chat_id))
    if row is None:
        session.add(JobRun(job=job, chat_id=chat_id, last_sent_date=day))
    else:
        row.last_sent_date = day
    await session.flush()
