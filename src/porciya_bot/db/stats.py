"""Daily totals (timezone-aware).

Data volumes are tiny (a group of friends), so we fetch a day's rows and aggregate in
Python. That keeps "local day" logic correct for any timezone without SQL date tricks.

Rule: if a user posted a daily summary screenshot for a day, it overrides the sum of meals
for that day. Calories burned are the sum of logged workouts, unless the summary
screenshot shows a burned total of its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from . import repo
from .models import Activity, DailySummary, Meal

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


# --- totals --------------------------------------------------------------------------------


@dataclass
class DayTotals:
    kcal: int = 0
    protein_g: int = 0
    fat_g: int = 0
    carbs_g: int = 0
    meals: int = 0
    source: Literal["none", "meals", "summary"] = "none"
    # Calories burned by exercise (counted fully against the day's budget).
    burned_kcal: int = 0
    activities: int = 0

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
        if s.burned_kcal:
            self.burned_kcal = s.burned_kcal

    def add_activity(self, a: Activity) -> None:
        self.burned_kcal += a.kcal_burned
        self.activities += 1


async def daily_totals(
    session: AsyncSession,
    user_id: int,
    day: date,
    tz: ZoneInfo,
    *,
    exclude_meal_id: int | None = None,
    exclude_activity_id: int | None = None,
) -> DayTotals:
    start_utc, end_utc = day_bounds_utc(day, tz)
    totals = DayTotals()
    for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id):
        if m.id != exclude_meal_id:
            totals.add_meal(m)
    for a in await repo.activities_between(session, start_utc, end_utc, user_id=user_id):
        if a.id != exclude_activity_id:
            totals.add_activity(a)
    summary = await session.get(DailySummary, (user_id, day))
    if summary is not None:
        totals.apply_summary(summary)
    return totals


# --- week ----------------------------------------------------------------------------------


@dataclass
class WeekStats:
    """The last ``len(days)`` local days, oldest first."""

    days: list[tuple[date, DayTotals]]
    # Meals logged from an app screenshot that also have Claude's photo estimate.
    checked_meals: int = 0
    checked_logged_kcal: int = 0
    checked_estimated_kcal: int = 0

    @property
    def logged_days(self) -> list[DayTotals]:
        return [d for _, d in self.days if d.source != "none"]

    def avg(self, attr: str) -> int:
        days = self.logged_days
        return round(sum(getattr(d, attr) for d in days) / len(days)) if days else 0

    @property
    def burned_kcal(self) -> int:
        return sum(d.burned_kcal for _, d in self.days)

    @property
    def workouts(self) -> int:
        return sum(d.activities for _, d in self.days)

    @property
    def photo_gap_pct(self) -> int | None:
        """How much more (or less, negative) the photos show than the app screenshots say."""
        if self.checked_meals == 0 or self.checked_logged_kcal <= 0:
            return None
        gap = self.checked_estimated_kcal - self.checked_logged_kcal
        return round(gap / self.checked_logged_kcal * 100)


async def week_stats(
    session: AsyncSession, user_id: int, today: date, tz: ZoneInfo, days: int = 7
) -> WeekStats:
    week = WeekStats(days=[])
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        week.days.append((day, await daily_totals(session, user_id, day, tz)))
    start_utc, _ = day_bounds_utc(today - timedelta(days=days - 1), tz)
    _, end_utc = day_bounds_utc(today, tz)
    for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id):
        if m.macros_source == "screenshot" and m.estimated_kcal:
            week.checked_meals += 1
            week.checked_logged_kcal += m.kcal
            week.checked_estimated_kcal += m.estimated_kcal
    return week
