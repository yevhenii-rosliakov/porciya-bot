"""The group's week: who logs their days, hits their protein, eats well.

The numbers are the person's own, the same as in their /week, wherever they were logged.
Nothing here carries a weight or anything it could be worked out from.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .db import repo, stats
from .profile import bmr_kcal, protein_target_g

DAYS = 7


@dataclass(frozen=True)
class Standing:
    user_id: int
    name: str
    complete_days: int
    # None: no protein target (no weight given, or a doctor sets the diet).
    protein_days: int | None
    # None: no meals, only workouts or a day summary.
    avg_score: float | None
    junk_meals: int
    workouts: int


async def leaderboard(
    session: AsyncSession,
    chat_id: int,
    now: datetime,
    settings: Settings,
    *,
    reminded_only: bool = False,
) -> list[Standing]:
    """People who logged something in this chat over the last ``DAYS`` days, best first;
    ``reminded_only`` leaves out those who opted out of the scheduled posts."""
    standings = []
    # A day of slack: everyone's days start by their own clock (/tz).
    since = now - timedelta(days=DAYS + 1)
    for user_id, newest in (await repo.logged_in_chat(session, chat_id, since)).items():
        user = await repo.get_user(session, user_id)
        if user is None or (reminded_only and not user.reminders):
            continue
        clock = settings.clock_for(user.timezone)
        today = clock.day_of(now)
        if newest < clock.start(today - timedelta(days=DAYS - 1)):
            continue
        entries = await repo.weights(session, user_id)
        kg = entries[-1].kg if entries else None
        week = await stats.week_stats(session, user_id, today, clock, DAYS, bmr=bmr_kcal(user, kg))
        protein_target = protein_target_g(user, kg)
        standings.append(
            Standing(
                user_id=user_id,
                name=user.first_name,
                complete_days=len(week.complete_days),
                protein_days=(
                    sum(d.protein_g >= protein_target for d in week.logged_days)
                    if protein_target
                    else None
                ),
                avg_score=week.avg_score,
                junk_meals=week.junk_meals,
                workouts=week.workouts,
            )
        )
    return sorted(
        standings,
        key=lambda s: (
            -s.complete_days,
            -(s.protein_days or 0),
            -(s.avg_score or 0),
            s.junk_meals,
            -s.workouts,
            s.name,
        ),
    )
