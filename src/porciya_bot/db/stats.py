"""Statistics: daily totals (timezone-aware), user stats, leaderboards, reminder targets.

Data volumes are tiny (a group of friends), so we fetch rows for a period and aggregate in
Python. That keeps "local day" logic correct for any timezone without SQL date tricks.

Rule: if a user posted a daily summary screenshot for a day, it overrides the sum of meals
for that day.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import repo
from .models import DailySummary, Meal, User

Period = Literal["week", "month"]
PERIOD_DAYS: dict[str, int] = {"week": 7, "month": 30}
STREAK_LOOKBACK_DAYS = 400


# --- time helpers --------------------------------------------------------------------------


def to_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def local_date(dt_utc_naive: datetime, tz: ZoneInfo) -> date:
    return dt_utc_naive.replace(tzinfo=UTC).astimezone(tz).date()


def day_bounds_utc(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) of a local day, as naive UTC datetimes (handles DST)."""
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return to_utc_naive(start), to_utc_naive(end)


def period_range(today: date, period: str) -> tuple[date, date]:
    days = PERIOD_DAYS.get(period, 7)
    return today - timedelta(days=days - 1), today


# --- totals --------------------------------------------------------------------------------


@dataclass
class DayTotals:
    kcal: int = 0
    protein_g: int = 0
    fat_g: int = 0
    carbs_g: int = 0
    meals: int = 0
    source: Literal["none", "meals", "summary"] = "none"

    def add_meal(self, m: Meal) -> None:
        self.kcal += m.kcal
        self.protein_g += m.protein_g
        self.fat_g += m.fat_g
        self.carbs_g += m.carbs_g
        self.meals += 1
        if self.source == "none":
            self.source = "meals"

    def apply_summary(self, s: DailySummary) -> None:
        self.kcal, self.protein_g, self.fat_g, self.carbs_g = (
            s.kcal,
            s.protein_g,
            s.fat_g,
            s.carbs_g,
        )
        self.source = "summary"


async def per_day_totals(
    session: AsyncSession,
    start: date,
    end_inclusive: date,
    tz: ZoneInfo,
    *,
    user_ids: list[int] | None = None,
    chat_id: int | None = None,
) -> dict[int, dict[date, DayTotals]]:
    """user_id -> local date -> totals, with daily summaries overriding meal sums."""
    start_utc, _ = day_bounds_utc(start, tz)
    _, end_utc = day_bounds_utc(end_inclusive, tz)
    meals = await repo.meals_between(session, start_utc, end_utc, chat_id=chat_id)
    if user_ids is not None:
        wanted = set(user_ids)
        meals = [m for m in meals if m.user_id in wanted]

    result: dict[int, dict[date, DayTotals]] = defaultdict(lambda: defaultdict(DayTotals))
    for m in meals:
        result[m.user_id][local_date(m.eaten_at, tz)].add_meal(m)

    summary_users = user_ids
    if chat_id is not None and user_ids is None:
        summary_users = await chat_member_ids(session, chat_id)
    for s in await repo.summaries_between(session, start, end_inclusive, summary_users):
        result[s.user_id][s.date].apply_summary(s)
    return {uid: dict(days) for uid, days in result.items()}


async def daily_totals(
    session: AsyncSession,
    user_id: int,
    day: date,
    tz: ZoneInfo,
    *,
    exclude_meal_id: int | None = None,
) -> DayTotals:
    start_utc, end_utc = day_bounds_utc(day, tz)
    totals = DayTotals()
    for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id):
        if m.id != exclude_meal_id:
            totals.add_meal(m)
    summary = await session.get(DailySummary, (user_id, day))
    if summary is not None:
        totals.apply_summary(summary)
    return totals


async def chat_member_ids(session: AsyncSession, chat_id: int) -> list[int]:
    """Users who belong to a chat: registered there or have logged meals there."""
    q1 = select(User.id).where(User.chat_id == chat_id)
    q2 = select(Meal.user_id).where(Meal.chat_id == chat_id).distinct()
    ids = set((await session.execute(q1)).scalars()) | set((await session.execute(q2)).scalars())
    return sorted(ids)


# --- user stats ----------------------------------------------------------------------------


@dataclass
class UserStats:
    period: str
    days: int
    days_logged: int = 0
    meals: int = 0
    junk_meals: int = 0
    avg_kcal: int = 0
    avg_protein_g: int = 0
    avg_fat_g: int = 0
    avg_carbs_g: int = 0
    avg_health: float | None = None
    days_over_goal: int = 0
    current_streak: int = 0
    best_streak: int = 0
    goal: int | None = None


def compute_streaks(logged_days: set[date], today: date) -> tuple[int, int]:
    """(current, best). Current streak may end yesterday if today isn't logged yet."""
    if not logged_days:
        return 0, 0
    best = run = 0
    prev: date | None = None
    for d in sorted(logged_days):
        run = run + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        best = max(best, run)
        prev = d
    anchor = today if today in logged_days else today - timedelta(days=1)
    current = 0
    while anchor in logged_days:
        current += 1
        anchor -= timedelta(days=1)
    return current, best


async def logged_days(session: AsyncSession, user_id: int, today: date, tz: ZoneInfo) -> set[date]:
    start = today - timedelta(days=STREAK_LOOKBACK_DAYS)
    start_utc, _ = day_bounds_utc(start, tz)
    _, end_utc = day_bounds_utc(today, tz)
    days = {
        local_date(m.eaten_at, tz)
        for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id)
    }
    days |= {s.date for s in await repo.summaries_between(session, start, today, [user_id])}
    return days


async def user_stats(
    session: AsyncSession, user: User, today: date, period: str, tz: ZoneInfo
) -> UserStats:
    start, end = period_range(today, period)
    stats = UserStats(period=period, days=(end - start).days + 1, goal=user.daily_kcal_goal)

    start_utc, _ = day_bounds_utc(start, tz)
    _, end_utc = day_bounds_utc(end, tz)
    meals = await repo.meals_between(session, start_utc, end_utc, user_id=user.id)
    stats.meals = len(meals)
    stats.junk_meals = sum(1 for m in meals if m.is_junk)
    if meals:
        stats.avg_health = round(sum(m.health_score for m in meals) / len(meals), 1)

    days = (await per_day_totals(session, start, end, tz, user_ids=[user.id])).get(user.id, {})
    if days:
        n = len(days)
        stats.days_logged = n
        stats.avg_kcal = round(sum(d.kcal for d in days.values()) / n)
        stats.avg_protein_g = round(sum(d.protein_g for d in days.values()) / n)
        stats.avg_fat_g = round(sum(d.fat_g for d in days.values()) / n)
        stats.avg_carbs_g = round(sum(d.carbs_g for d in days.values()) / n)
        if user.daily_kcal_goal:
            stats.days_over_goal = sum(1 for d in days.values() if d.kcal > user.daily_kcal_goal)

    stats.current_streak, stats.best_streak = compute_streaks(
        await logged_days(session, user.id, today, tz), today
    )
    return stats


# --- leaderboards --------------------------------------------------------------------------


@dataclass
class LeaderEntry:
    user_id: int
    name: str
    value: float


@dataclass
class Leaderboards:
    period: str
    most_meals: list[LeaderEntry] = field(default_factory=list)
    healthiest: list[LeaderEntry] = field(default_factory=list)
    junk_king: list[LeaderEntry] = field(default_factory=list)
    over_goal: list[LeaderEntry] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.most_meals or self.healthiest or self.junk_king or self.over_goal)

    def as_dict(self) -> dict:
        def conv(items: list[LeaderEntry]) -> list[dict]:
            return [{"name": e.name, "value": e.value} for e in items]

        return {
            "period": self.period,
            "most_meals": conv(self.most_meals),
            "healthiest_avg_score": conv(self.healthiest),
            "junk_king": conv(self.junk_king),
            "most_days_over_goal": conv(self.over_goal),
        }


async def leaderboards(
    session: AsyncSession,
    chat_id: int,
    today: date,
    period: str,
    tz: ZoneInfo,
    *,
    top_n: int = 3,
    min_meals_for_health: int = 3,
) -> Leaderboards:
    start, end = period_range(today, period)
    start_utc, _ = day_bounds_utc(start, tz)
    _, end_utc = day_bounds_utc(end, tz)
    meals = await repo.meals_between(session, start_utc, end_utc, chat_id=chat_id)
    member_ids = sorted(set(await chat_member_ids(session, chat_id)) | {m.user_id for m in meals})
    users = {
        u.id: u
        for u in (await session.execute(select(User).where(User.id.in_(member_ids)))).scalars()
    }

    def name(uid: int) -> str:
        u = users.get(uid)
        return (u.first_name or u.username or str(uid)) if u else str(uid)

    count: dict[int, int] = defaultdict(int)
    junk: dict[int, int] = defaultdict(int)
    health: dict[int, list[int]] = defaultdict(list)
    for m in meals:
        count[m.user_id] += 1
        junk[m.user_id] += int(m.is_junk)
        health[m.user_id].append(m.health_score)

    def top(values: dict[int, float], *, reverse: bool = True) -> list[LeaderEntry]:
        items = [(uid, v) for uid, v in values.items() if v > 0]
        items.sort(key=lambda kv: (-kv[1] if reverse else kv[1], name(kv[0])))
        return [LeaderEntry(uid, name(uid), v) for uid, v in items[:top_n]]

    boards = Leaderboards(period=period)
    boards.most_meals = top(dict(count))
    boards.junk_king = top(dict(junk))
    avg_health = {
        uid: round(sum(v) / len(v), 1)
        for uid, v in health.items()
        if len(v) >= min_meals_for_health
    }
    boards.healthiest = top(avg_health)

    totals = await per_day_totals(session, start, end, tz, user_ids=member_ids)
    over: dict[int, int] = {}
    for uid, days in totals.items():
        goal = users[uid].daily_kcal_goal if uid in users else None
        if goal:
            over[uid] = sum(1 for d in days.values() if d.kcal > goal)
    boards.over_goal = top(over)
    return boards


# --- reminders -----------------------------------------------------------------------------


async def reminder_targets(
    session: AsyncSession, chat_id: int, today: date, tz: ZoneInfo, *, lookback_days: int = 7
) -> list[User]:
    """Users with >=1 meal in this chat in the last `lookback_days` days (incl. today) but no
    daily summary for today."""
    start_utc, _ = day_bounds_utc(today - timedelta(days=lookback_days - 1), tz)
    _, end_utc = day_bounds_utc(today, tz)
    active = {
        m.user_id for m in await repo.meals_between(session, start_utc, end_utc, chat_id=chat_id)
    }
    if not active:
        return []
    done = {s.user_id for s in await repo.summaries_between(session, today, today, list(active))}
    ids = sorted(active - done)
    rows = await session.execute(select(User).where(User.id.in_(ids)).order_by(User.first_name))
    return list(rows.scalars())
