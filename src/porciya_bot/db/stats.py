"""Daily totals (timezone-aware).

Data volumes are tiny (a group of friends), so we fetch a day's rows and aggregate in
Python. That keeps "local day" logic correct for any timezone without SQL date tricks.

Rule: if a user posted a daily summary screenshot for a day, it overrides the sum of meals
for that day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from . import repo
from .models import DailySummary, Meal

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
