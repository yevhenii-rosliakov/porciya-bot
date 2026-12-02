from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from porciya_bot.db import repo, stats

from .helpers import add_meal, add_user

TZ = ZoneInfo("Europe/Warsaw")  # UTC+1 in December, UTC+2 in summer


def test_day_bounds_handle_dst() -> None:
    start, end = stats.day_bounds_utc(date(2026, 3, 29), TZ)  # DST starts: 23h day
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

        d1 = await stats.daily_totals(s, 1, date(2026, 12, 1), TZ)
        d2 = await stats.daily_totals(s, 1, date(2026, 12, 2), TZ)
    assert (d1.kcal, d1.meals, d1.source) == (400, 1, "meals")
    assert (d2.kcal, d2.meals) == (500, 2)


async def test_daily_totals_exclude_meal(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        m = await add_meal(s, 1, datetime(2026, 12, 2, 12, 0), 700)
        await add_meal(s, 1, datetime(2026, 12, 2, 13, 0), 100)
        totals = await stats.daily_totals(s, 1, date(2026, 12, 2), TZ, exclude_meal_id=m.id)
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
        totals = await stats.daily_totals(s, 1, date(2026, 12, 2), TZ)
        per_day = await stats.per_day_totals(s, date(2026, 12, 1), date(2026, 12, 2), TZ)
    assert (totals.kcal, totals.protein_g, totals.meals, totals.source) == (2000, 95, 2, "summary")
    assert per_day[1][date(2026, 12, 2)].kcal == 2000
    assert date(2026, 12, 1) not in per_day[1]


def test_streaks() -> None:
    today = date(2026, 12, 10)
    days = {date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8, 9)}
    assert stats.compute_streaks(days, today) == (3, 4)  # today not logged yet: streak to 9th
    assert stats.compute_streaks(days | {today}, today) == (4, 4)
    assert stats.compute_streaks({date(2026, 12, 5)}, today) == (0, 1)
    assert stats.compute_streaks(set(), today) == (0, 0)


async def test_user_stats(db) -> None:
    today = date(2026, 12, 10)
    async with db.session() as s:
        user = await add_user(s, 1, goal=1000)
        await add_meal(s, 1, datetime(2026, 12, 10, 9, 0), 1200, junk=True, score=2)
        await add_meal(s, 1, datetime(2026, 12, 9, 9, 0), 600, score=8)
        await add_meal(s, 1, datetime(2026, 11, 1, 9, 0), 600)  # outside week
        await s.commit()
        st = await stats.user_stats(s, user, today, "week", TZ)
    assert st.meals == 2 and st.junk_meals == 1
    assert st.days_logged == 2 and st.avg_kcal == 900
    assert st.avg_health == 5.0
    assert st.days_over_goal == 1
    assert (st.current_streak, st.best_streak) == (2, 2)


async def test_leaderboards(db) -> None:
    today = date(2026, 12, 10)
    noon = datetime(2026, 12, 10, 11, 0)
    async with db.session() as s:
        await add_user(s, 1, name="Оля", goal=1000)
        await add_user(s, 2, name="Петро", goal=3000)
        await add_user(s, 3, name="Чужий", chat_id=-999)
        for i in range(4):
            await add_meal(s, 1, noon.replace(hour=6 + i), 400, score=9)
        for i in range(3):
            await add_meal(s, 2, noon.replace(hour=6 + i), 900, junk=True, score=2)
        await add_meal(s, 3, noon, 5000, chat_id=-999, junk=True)
        await s.commit()
        boards = await stats.leaderboards(s, -100, today, "week", TZ)
    assert [(e.name, e.value) for e in boards.most_meals] == [("Оля", 4), ("Петро", 3)]
    assert [(e.name, e.value) for e in boards.healthiest] == [("Оля", 9.0), ("Петро", 2.0)]
    assert [(e.name, e.value) for e in boards.junk_king] == [("Петро", 3)]
    # Оля ate 1600 > 1000 goal; Петро 2700 < 3000.
    assert [(e.name, e.value) for e in boards.over_goal] == [("Оля", 1)]
    assert "Чужий" not in str(boards.as_dict())


async def test_leaderboards_health_needs_min_meals(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_meal(s, 1, datetime(2026, 12, 10, 9, 0), score=10)
        await s.commit()
        boards = await stats.leaderboards(s, -100, date(2026, 12, 10), "month", TZ)
    assert boards.healthiest == []
    assert len(boards.most_meals) == 1


async def test_find_meal_by_message_and_forget(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        m = await add_meal(s, 1, datetime(2026, 12, 10, 9, 0), message_id=55)
        m.source_message_ids = "55,56,57"
        await repo.add_joke(s, 1, "жарт")
        await s.commit()
        assert (await repo.find_meal_by_message(s, -100, 56)).id == m.id
        assert await repo.find_meal_by_message(s, -100, 5) is None
        assert await repo.forget_user(s, 1)
        await s.commit()
        assert await repo.get_user(s, 1) is None
        assert await repo.recent_jokes(s, 1, 10) == []


async def test_jokes_are_capped(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        for i in range(repo.JOKES_KEEP_PER_USER + 5):
            await repo.add_joke(s, 1, f"j{i}")
        await s.commit()
        recent = await repo.recent_jokes(s, 1, 100)
    assert len(recent) == repo.JOKES_KEEP_PER_USER
    assert recent[0] == f"j{repo.JOKES_KEEP_PER_USER + 4}"
