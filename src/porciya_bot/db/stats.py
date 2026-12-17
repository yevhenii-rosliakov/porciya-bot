"""Daily totals (timezone-aware).

Data volumes are tiny (a group of friends), so we fetch a day's rows and aggregate in
Python. That keeps "local day" logic correct for any timezone without SQL date tricks.

Rule: if a user posted a daily summary screenshot for a day, it overrides the sum of meals
for that day. Calories burned are the sum of logged workouts, unless the summary
screenshot shows a burned total of its own; the same for fibre. Alcohol always comes from
the meals (day screenshots don't show it).

A day with one logged snack isn't a day of eating: averages and the maintenance estimate
use only complete days (see ``DayTotals.is_complete``).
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


# A day without a summary screenshot counts as complete with at least this many meals...
MIN_MEALS_FOR_COMPLETE_DAY = 2
# ...and (when the BMR is known) at least this share of the BMR eaten: below it, meals were
# almost certainly left unlogged.
MIN_COMPLETE_DAY_BMR_SHARE = 0.6

# --- totals --------------------------------------------------------------------------------


@dataclass
class DayTotals:
    kcal: int = 0
    protein_g: int = 0
    fat_g: int = 0
    carbs_g: int = 0
    alcohol_g: int = 0
    fiber_g: int = 0
    meals: int = 0
    source: Literal["none", "meals", "summary"] = "none"
    # Calories burned by exercise (a share of them goes into the day's budget, see
    # profile.targets).
    burned_kcal: int = 0
    activities: int = 0

    def add_meal(self, m: Meal) -> None:
        self.kcal += m.kcal
        self.protein_g += m.protein_g
        self.fat_g += m.fat_g
        self.carbs_g += m.carbs_g
        self.alcohol_g += m.alcohol_g or 0
        self.fiber_g += m.fiber_g or 0
        self.meals += 1
        if self.source == "none":
            self.source = "meals"

    def is_complete(self, bmr: int | None) -> bool:
        """Whether the day looks fully logged: a day-summary screenshot always is;
        otherwise ``MIN_MEALS_FOR_COMPLETE_DAY`` meals and, when the BMR is known, at
        least ``MIN_COMPLETE_DAY_BMR_SHARE`` of it eaten."""
        if self.source == "summary":
            return True
        if self.meals < MIN_MEALS_FOR_COMPLETE_DAY:
            return False
        return bmr is None or self.kcal >= bmr * MIN_COMPLETE_DAY_BMR_SHARE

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
        if s.fiber_g:
            self.fiber_g = s.fiber_g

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


async def range_totals(
    session: AsyncSession, user_id: int, first: date, last: date, tz: ZoneInfo
) -> list[tuple[date, DayTotals]]:
    """Totals for every local day ``first``..``last`` (inclusive), oldest first, in three
    queries instead of three per day."""
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    out = {d: DayTotals() for d in days}
    start_utc, _ = day_bounds_utc(first, tz)
    _, end_utc = day_bounds_utc(last, tz)
    for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id):
        day = local_date(m.eaten_at, tz)
        if day in out:
            out[day].add_meal(m)
    for a in await repo.activities_between(session, start_utc, end_utc, user_id=user_id):
        day = local_date(a.done_at, tz)
        if day in out:
            out[day].add_activity(a)
    for summary in await repo.summaries_between(session, user_id, first, last):
        if summary.date in out:
            out[summary.date].apply_summary(summary)
    return [(d, out[d]) for d in days]


# --- week ----------------------------------------------------------------------------------


@dataclass
class WeekStats:
    """The last ``len(days)`` local days, oldest first."""

    days: list[tuple[date, DayTotals]]
    # For telling complete days from partly logged ones (None: meal count only).
    bmr: int | None = None
    # Meals logged from an app screenshot that also have Claude's photo estimate.
    checked_meals: int = 0
    checked_logged_kcal: int = 0
    checked_estimated_kcal: int = 0

    @property
    def logged_days(self) -> list[DayTotals]:
        return [d for _, d in self.days if d.source != "none"]

    @property
    def complete_days(self) -> list[DayTotals]:
        return [d for d in self.logged_days if d.is_complete(self.bmr)]

    def avg(self, attr: str) -> int:
        """Average over complete days only: a half-logged day would drag it down."""
        days = self.complete_days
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
    session: AsyncSession,
    user_id: int,
    today: date,
    tz: ZoneInfo,
    days: int = 7,
    *,
    bmr: int | None = None,
) -> WeekStats:
    first = today - timedelta(days=days - 1)
    week = WeekStats(days=await range_totals(session, user_id, first, today, tz), bmr=bmr)
    start_utc, _ = day_bounds_utc(first, tz)
    _, end_utc = day_bounds_utc(today, tz)
    for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id):
        if m.macros_source == "screenshot" and m.estimated_kcal:
            week.checked_meals += 1
            week.checked_logged_kcal += m.kcal
            week.checked_estimated_kcal += m.estimated_kcal
    return week
