"""Maintenance learned from what the person really eats and how their weight moves.

The Mifflin-St Jeor formula × an activity factor is off by ±10–20% for many people.
After a few weeks of logging, the data says it better: whatever the person ate on average,
minus the energy that went into (or came out of) body weight, is what they burn.

    maintenance ≈ avg daily intake − (weight change per day × 7700 kcal/kg)
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from .clock import DayClock
from .db import stats
from .db.models import User, WeightEntry
from .db.stats import DayTotals
from .profile import DEFAULT_WORKOUT_EATBACK, KCAL_PER_KG, Targets, bmr_kcal, targets

# Days of history looked at (the days before today: today isn't over yet).
MAINTENANCE_WINDOW_DAYS = 28
# Less data than this and water swings or a few unlogged days decide the answer.
MIN_COMPLETE_DAYS = 14
MIN_WEIGH_INS = 4
MIN_WEIGH_IN_SPAN_DAYS = 14
# Anything outside BMR × these is a logging problem, not a metabolism.
MIN_BMR_MULTIPLE, MAX_BMR_MULTIPLE = 1.1, 2.5


def _slope_kg_per_day(weights: Sequence[WeightEntry]) -> float:
    """Least-squares slope of weight over time: every weigh-in counts, so one salty
    evening moves the trend far less than comparing the first and last weigh-in."""
    t0 = weights[0].recorded_at
    xs = [(w.recorded_at - t0).total_seconds() / 86400 for w in weights]
    ys = [w.kg for w in weights]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / var


def estimated_maintenance(
    days: Sequence[DayTotals],
    weights: Sequence[WeightEntry],
    *,
    bmr: int | None,
    eatback: float = DEFAULT_WORKOUT_EATBACK,
) -> int | None:
    """Observed daily maintenance on a day without workouts, or None without enough data.

    ``days`` are the window's days, ``weights`` the weigh-ins inside it. Needs at least
    ``MIN_COMPLETE_DAYS`` complete days (incomplete ones would make intake look low) and
    ``MIN_WEIGH_INS`` weigh-ins spread over ``MIN_WEIGH_IN_SPAN_DAYS`` days.

    The share of workout kcal that ``targets()`` adds back on workout days is taken out
    here, so averaged over the weeks the budget still equals what the person burns.
    """
    if bmr is None:
        return None
    complete = [d for d in days if d.is_complete(bmr)]
    if len(complete) < MIN_COMPLETE_DAYS:
        return None
    weights = sorted(weights, key=lambda w: w.recorded_at)
    if len(weights) < MIN_WEIGH_INS:
        return None
    span = weights[-1].recorded_at - weights[0].recorded_at
    if span < timedelta(days=MIN_WEIGH_IN_SPAN_DAYS):
        return None
    intake = sum(d.kcal for d in complete) / len(complete)
    eaten_back = sum(d.burned_kcal for d in complete) * eatback / len(complete)
    raw = intake - _slope_kg_per_day(weights) * KCAL_PER_KG - eaten_back
    return round(min(bmr * MAX_BMR_MULTIPLE, max(bmr * MIN_BMR_MULTIPLE, raw)))


async def observed_maintenance(
    session: AsyncSession,
    user: User | None,
    entries: list[WeightEntry],
    today: date,
    clock: DayClock,
    eatback: float = DEFAULT_WORKOUT_EATBACK,
) -> int | None:
    """``estimated_maintenance`` over the ``MAINTENANCE_WINDOW_DAYS`` days before today."""
    if user is None or not entries:
        return None
    bmr = bmr_kcal(user, entries[-1].kg)
    if bmr is None:
        return None
    first = today - timedelta(days=MAINTENANCE_WINDOW_DAYS)
    days = await stats.range_totals(session, user.id, first, today - timedelta(days=1), clock)
    _, end_utc = clock.bounds(today)
    window = [e for e in entries if clock.start(first) <= e.recorded_at < end_utc]
    return estimated_maintenance([d for _, d in days], window, bmr=bmr, eatback=eatback)


async def day_targets(
    session: AsyncSession,
    user: User,
    entries: list[WeightEntry],
    today: date,
    clock: DayClock,
    burned_today: int = 0,
    *,
    eatback: float = DEFAULT_WORKOUT_EATBACK,
) -> Targets | None:
    """The person's targets for ``today``, on the observed maintenance when there's enough
    data. ``entries`` are all of their weigh-ins, oldest first."""
    return targets(
        user,
        entries[-1].kg if entries else None,
        burned_today,
        eatback=eatback,
        observed_maintenance=await observed_maintenance(
            session, user, entries, today, clock, eatback
        ),
    )
