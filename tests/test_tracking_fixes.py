"""Day summaries, /undo, weigh-ins, the logical day, quota refunds, shutdown, long replies."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from zoneinfo import ZoneInfo

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity, DailySummary
from porciya_bot.formatting import format_today
from porciya_bot.migrate import upgrade_to_head

from .conftest import ROOT
from .fakes_anthropic import classify_json, day_json, extract_json, review_json, text_response
from .helpers import add_meal, add_user
from .test_new_features import text_meal
from .test_pipeline import make_pipeline, meal

TZ = ZoneInfo("Europe/Warsaw")
DAY = date(2026, 12, 2)


def at(hour: int, minute: int = 0, day: int = 2) -> datetime:
    """A naive UTC moment in December 2026 (Warsaw is one hour ahead)."""
    return datetime(2026, 12, day, hour, minute)


def workout(kcal: int, done_at: datetime, uid: int = 1) -> Activity:
    return Activity(user_id=uid, chat_id=-100, message_id=1, done_at=done_at, kcal_burned=kcal)


async def add_summary(session, uid: int = 1, *, recorded_at: datetime, **kw) -> DailySummary:
    numbers = {"kcal": 2000, "protein_g": 90, "fat_g": 70, "carbs_g": 240}
    return await repo.upsert_daily_summary(
        session, user_id=uid, day=DAY, recorded_at=recorded_at, **(numbers | kw)
    )


def migrated_to(path, revision: str) -> str:
    url = f"sqlite:///{path}"
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, revision)
    return url


# --- A1. entries logged after a day summary ----------------------------------------------


async def test_entries_after_the_summary_are_added_on_top(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_meal(s, 1, at(8), 500)  # already on the screenshot
        await repo.add_activity(s, workout(300, at(9)))
        await add_summary(s, recorded_at=at(17), fiber_g=20, burned_kcal=350)
        late = await add_meal(s, 1, at(19), 400)
        late.fiber_g, late.alcohol_g = 5, 12
        await repo.add_activity(s, workout(200, at(20)))
        await s.commit()
        day = await stats.daily_totals(s, 1, DAY, TZ)
        ranged = dict(await stats.range_totals(s, 1, date(2026, 12, 1), DAY, TZ))[DAY]
        without = await stats.daily_totals(s, 1, DAY, TZ, exclude_meal_id=late.id)
    assert (day.kcal, day.protein_g, day.fat_g, day.carbs_g) == (2400, 100, 80, 250)
    assert (day.fiber_g, day.alcohol_g, day.burned_kcal) == (25, 12, 550)
    assert (day.source, day.meals, day.after_summary) == ("summary", 2, 2)
    assert ranged == day  # /week sees the same day as /today
    assert (without.kcal, without.fiber_g) == (2000, 20)
    assert "записане після нього (2)" in format_today("Оля", day, "uk")


async def test_summary_without_fibre_or_burned_keeps_the_entries_sum(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        early = await add_meal(s, 1, at(8), 500)
        early.fiber_g = 7
        await repo.add_activity(s, workout(300, at(9)))
        await add_summary(s, recorded_at=at(17))
        late = await add_meal(s, 1, at(19), 400)
        late.fiber_g = 5
        await repo.add_activity(s, workout(200, at(20)))
        await s.commit()
        day = await stats.daily_totals(s, 1, DAY, TZ)
    # Each entry counted once, not twice.
    assert (day.kcal, day.fiber_g, day.burned_kcal) == (2400, 12, 500)


async def test_summary_without_a_timestamp_overrides_everything(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        row = await add_summary(s, recorded_at=at(17), burned_kcal=350)
        row.recorded_at = None  # stored before the migration
        await add_meal(s, 1, at(19), 400)
        await repo.add_activity(s, workout(200, at(20)))
        await s.commit()
        day = await stats.daily_totals(s, 1, DAY, TZ)
    assert (day.kcal, day.burned_kcal, day.after_summary) == (2000, 350, 0)


async def test_a_new_summary_absorbs_what_was_logged_before_it(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_summary(s, recorded_at=at(12), kcal=1000)
        await add_meal(s, 1, at(14), 400)
        await add_summary(s, recorded_at=at(17), kcal=1400)
        await s.commit()
        assert (await stats.daily_totals(s, 1, DAY, TZ)).kcal == 1400


async def test_meal_after_a_posted_summary_shows_in_today(
    db, settings, fake_bot, monkeypatch
) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("day_screenshot")),
            text_response(extract_json(kcal=1500)),
            text_response(day_json()),
            text_response(review_json(kcal=600)),
        ],
    )
    monkeypatch.setattr("porciya_bot.pipeline.utcnow", lambda: at(15))
    await p.process(meal(20))
    monkeypatch.setattr("porciya_bot.pipeline.utcnow", lambda: at(18))
    await p.process(text_meal())
    async with db.session() as s:
        assert (await s.execute(select(DailySummary))).scalar_one().recorded_at == at(15)
        assert (await stats.daily_totals(s, 7, DAY, TZ)).kcal == 2100


def test_migration_0007_applies_to_a_database_at_0006(tmp_path) -> None:
    path = tmp_path / "m.db"
    url = migrated_to(path, "0006_nutrition_fields")
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO users (id, chat_id, first_name, created_at) "
        "VALUES (1, -100, 'a', '2026-12-01')"
    )
    conn.execute(
        "INSERT INTO daily_summaries (user_id, date, kcal, protein_g, fat_g, carbs_g, "
        "burned_kcal, source) VALUES (1, '2026-12-02', 2000, 90, 70, 240, 0, 'screenshot')"
    )
    conn.commit()
    conn.close()
    upgrade_to_head(ROOT / "migrations", url)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT kcal, recorded_at FROM daily_summaries").fetchall() == [
        (2000, None)
    ]
    conn.close()
