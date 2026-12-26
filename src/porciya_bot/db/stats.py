"""Daily totals (timezone-aware).

Data volumes are tiny (a group of friends), so we fetch a day's rows and aggregate in
Python. That keeps "local day" logic correct for any timezone without SQL date tricks.

Rule: if a user posted a daily summary screenshot for a day, it replaces the sum of the
meals logged before it; meals and workouts logged after it are added on top. Calories
burned are the sum of logged workouts, unless the summary screenshot shows a burned total
of its own (then: that total plus the later workouts); the same for fibre. Alcohol always
comes from the meals (day screenshots don't show it).

A day with one logged snack isn't a day of eating: averages and the maintenance estimate
use only complete days (see ``DayTotals.is_complete``).
"""

from __future__ import annotations

from collections.abc import Sequence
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
    # Meals and workouts logged after the day's summary and added on top of it.
    after_summary: int = 0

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

    def apply_summary(
        self, s: DailySummary, meals: Sequence[Meal] = (), activities: Sequence[Activity] = ()
    ) -> None:
        """Replace what was logged up to the summary with its numbers; ``meals`` and
        ``activities`` are all of the day's entries (already added to these totals)."""
        # A summary from before ``recorded_at`` existed overrides everything.
        later = [m for m in meals if s.recorded_at and m.eaten_at > s.recorded_at]
        later_workouts = [a for a in activities if s.recorded_at and a.done_at > s.recorded_at]
        self.kcal = s.kcal + sum(m.kcal for m in later)
        self.protein_g = s.protein_g + sum(m.protein_g for m in later)
        self.fat_g = s.fat_g + sum(m.fat_g for m in later)
        self.carbs_g = s.carbs_g + sum(m.carbs_g for m in later)
        # Not shown on the screenshot → the entries' own sum already covers the whole day.
        if s.fiber_g:
            self.fiber_g = s.fiber_g + sum(m.fiber_g or 0 for m in later)
        if s.burned_kcal:
            self.burned_kcal = s.burned_kcal + sum(a.kcal_burned for a in later_workouts)
        self.source = "summary"
        self.after_summary = len(later) + len(later_workouts)

    def add_activity(self, a: Activity) -> None:
        self.burned_kcal += a.kcal_burned
        self.activities += 1

    @classmethod
    def of(
        cls, meals: Sequence[Meal], activities: Sequence[Activity], summary: DailySummary | None
    ) -> DayTotals:
        """The totals of one day from all of its entries."""
        totals = cls()
        for m in meals:
            totals.add_meal(m)
        for a in activities:
            totals.add_activity(a)
        if summary is not None:
            totals.apply_summary(summary, meals, activities)
        return totals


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
    meals = await repo.meals_between(session, start_utc, end_utc, user_id=user_id)
    workouts = await repo.activities_between(session, start_utc, end_utc, user_id=user_id)
    return DayTotals.of(
        [m for m in meals if m.id != exclude_meal_id],
        [a for a in workouts if a.id != exclude_activity_id],
        await session.get(DailySummary, (user_id, day)),
    )


async def range_totals(
    session: AsyncSession, user_id: int, first: date, last: date, tz: ZoneInfo
) -> list[tuple[date, DayTotals]]:
    """Totals for every local day ``first``..``last`` (inclusive), oldest first, in three
    queries instead of three per day."""
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    meals: dict[date, list[Meal]] = {d: [] for d in days}
    workouts: dict[date, list[Activity]] = {d: [] for d in days}
    start_utc, _ = day_bounds_utc(first, tz)
    _, end_utc = day_bounds_utc(last, tz)
    for m in await repo.meals_between(session, start_utc, end_utc, user_id=user_id):
        meals[local_date(m.eaten_at, tz)].append(m)
    for a in await repo.activities_between(session, start_utc, end_utc, user_id=user_id):
        workouts[local_date(a.done_at, tz)].append(a)
    summaries = {s.date: s for s in await repo.summaries_between(session, user_id, first, last)}
    return [(d, DayTotals.of(meals[d], workouts[d], summaries.get(d))) for d in days]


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
