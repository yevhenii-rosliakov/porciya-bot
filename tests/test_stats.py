from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from porciya_bot.clock import DayClock
from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity
from porciya_bot.formatting import format_today

from .helpers import add_meal, add_user

CLOCK = DayClock(ZoneInfo("Europe/Warsaw"))  # UTC+1 in December, UTC+2 in summer


def test_day_bounds_handle_dst() -> None:
    start, end = CLOCK.bounds(date(2026, 3, 29))  # DST starts: 23h day
    assert start == datetime(2026, 3, 28, 23, 0)
    assert end == datetime(2026, 3, 29, 22, 0)


async def test_daily_totals_respect_timezone_boundaries(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        # 23:30 local on Dec 1 (22:30 UTC) -> Dec 1
        await add_meal(s, 1, datetime(2026, 12, 1, 22, 30), 400)
        # 00:30 local on Dec 2 (23:30 UTC Dec 1) -> Dec 2
        await add_meal(s, 1, datetime(2026, 12, 1, 23, 30), 300)
        await add_meal(s, 1, datetime(2026, 12, 2, 12, 0), 200)
        await s.commit()

        d1 = await stats.daily_totals(s, 1, date(2026, 12, 1), CLOCK)
        d2 = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
    assert (d1.kcal, d1.meals, d1.source) == (400, 1, "meals")
    assert (d2.kcal, d2.meals) == (500, 2)


async def test_daily_totals_exclude_meal(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        m = await add_meal(s, 1, datetime(2026, 12, 2, 12, 0), 700)
        await add_meal(s, 1, datetime(2026, 12, 2, 13, 0), 100)
        totals = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK, exclude_meal_id=m.id)
    assert totals.kcal == 100


async def test_summary_overrides_meal_sum(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_meal(s, 1, datetime(2026, 12, 2, 8, 0), 500)
        await add_meal(s, 1, datetime(2026, 12, 2, 12, 0), 600)
        await repo.upsert_daily_summary(
            s, user_id=1, day=date(2026, 12, 2), kcal=2100, protein_g=90, fat_g=70, carbs_g=250
        )
        # Upsert again replaces the values.
        await repo.upsert_daily_summary(
            s, user_id=1, day=date(2026, 12, 2), kcal=2000, protein_g=95, fat_g=70, carbs_g=240
        )
        await s.commit()
        totals = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
        other_day = await stats.daily_totals(s, 1, date(2026, 12, 1), CLOCK)
    assert (totals.kcal, totals.protein_g, totals.meals, totals.source) == (2000, 95, 2, "summary")
    assert other_day.source == "none"


def _workout(kcal: int, at: datetime) -> Activity:
    return Activity(user_id=1, chat_id=-100, message_id=1, done_at=at, kcal_burned=kcal)


async def test_burned_kcal_sums_workouts_unless_summary_has_its_own(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_meal(s, 1, datetime(2026, 12, 2, 12, 0), 1800)
        a = await repo.add_activity(s, _workout(300, datetime(2026, 12, 2, 7, 0)))
        await repo.add_activity(s, _workout(200, datetime(2026, 12, 2, 18, 0)))
        await repo.add_activity(s, _workout(999, datetime(2026, 12, 1, 18, 0)))  # other day
        await s.commit()
        totals = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
        without = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK, exclude_activity_id=a.id)
        await repo.upsert_daily_summary(
            s,
            user_id=1,
            day=date(2026, 12, 2),
            kcal=2000,
            protein_g=90,
            fat_g=70,
            carbs_g=240,
            burned_kcal=650,
        )
        with_summary = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
    assert (totals.burned_kcal, totals.activities) == (500, 2)
    assert without.burned_kcal == 200
    assert with_summary.burned_kcal == 650
    text = format_today("Оля", totals, "uk")
    assert "Спалено: 500 ккал" in text


async def test_forget_user_deletes_everything(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_meal(s, 1, datetime(2026, 12, 10, 9, 0), message_id=55)
        await repo.add_joke(s, 1, "жарт")
        await repo.add_weight(s, 1, 100.0)
        await repo.add_activity(s, _workout(300, datetime(2026, 12, 10, 7, 0)))
        await s.commit()
        assert await repo.forget_user(s, 1)
        await s.commit()
        assert await repo.get_user(s, 1) is None
        assert await repo.recent_jokes(s, 1, 10) == []
        assert await repo.weights(s, 1) == []
        assert (
            await repo.activities_between(
                s, datetime(2026, 12, 1), datetime(2026, 12, 31), user_id=1
            )
            == []
        )


async def test_jokes_are_capped(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        for i in range(repo.JOKES_KEEP_PER_USER + 5):
            await repo.add_joke(s, 1, f"j{i}")
        await s.commit()
        recent = await repo.recent_jokes(s, 1, 100)
    assert len(recent) == repo.JOKES_KEEP_PER_USER
    assert recent[0] == f"j{repo.JOKES_KEEP_PER_USER + 4}"
