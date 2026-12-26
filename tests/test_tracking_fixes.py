"""Day summaries, /undo, weigh-ins, the logical day, quota refunds, shutdown, long replies."""

from __future__ import annotations

import inspect
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram.filters import CommandObject
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity, DailySummary, Meal, utcnow
from porciya_bot.formatting import format_today
from porciya_bot.handlers.commands import build_router
from porciya_bot.migrate import upgrade_to_head

from .conftest import ROOT
from .fakes_anthropic import classify_json, day_json, extract_json, review_json, text_response
from .helpers import add_meal, add_user
from .test_new_features import text_meal
from .test_pipeline import count, make_pipeline, meal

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


class Commands:
    """Runs command handlers and collects their replies."""

    def __init__(self, settings, db, pipeline=None, analyzer=None) -> None:
        pipeline = pipeline or SimpleNamespace(user_language=self._language)
        router = build_router(settings, db, pipeline, analyzer)  # type: ignore[arg-type]
        self.handlers = {h.callback.__name__: h.callback for h in router.message.handlers}
        self.replies: list[str] = []

    @staticmethod
    async def _language(user_id: int) -> str:
        return "uk"

    async def run(self, name: str, args: str | None = None, *, uid: int = 7, reply_to=None) -> str:
        async def reply(text: str) -> None:
            self.replies.append(text)

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=uid, first_name="Оля", username=None),
            chat=SimpleNamespace(id=-100, type="supergroup"),
            message_id=500,
            reply_to_message=SimpleNamespace(message_id=reply_to) if reply_to else None,
            reply=reply,
        )
        handler = self.handlers[f"cmd_{name}"]
        params = inspect.signature(handler).parameters
        extra = {"command": CommandObject(command=name, args=args)} if "command" in params else {}
        await handler(message, **extra)
        return self.replies[-1]


@pytest.fixture
def commands(settings, db) -> Commands:
    return Commands(settings, db)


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
    row = conn.execute(
        "SELECT kcal, recorded_at, chat_id, source_message_ids, reply_message_id "
        "FROM daily_summaries"
    ).fetchall()
    assert row == [(2000, None, None, "", None)]
    conn.close()


# --- A3. mistyped weigh-ins --------------------------------------------------------------


async def test_second_weight_on_the_same_day_replaces_the_first(db, commands, monkeypatch) -> None:
    async def weigh(kg: str, now: datetime) -> str:
        monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: now)
        return await commands.run("weight", kg)

    assert "Замінив" not in await weigh("90", at(7, day=1))
    first = await weigh("809", at(7))
    assert "Напиши вагу" in first  # not a plausible weight, nothing saved
    await weigh("80.9", at(7))
    fixed = await weigh("89", at(8))
    assert "було 80.9 кг" in fixed and "<b>89 кг</b>" in fixed
    # Compared with yesterday, not with the typo.
    assert "90 кг, 01.12" in fixed
    async with db.session() as s:
        assert [(e.kg, e.recorded_at) for e in await repo.weights(s, 7)] == [
            (90.0, at(7, day=1)),
            (89.0, at(8)),
        ]


async def test_replacing_the_very_first_weight_says_so(commands) -> None:
    await commands.run("weight", "809.5")
    await commands.run("weight", "80")
    reply = await commands.run("weight", "90")
    assert "Тепер буде з чим порівнювати" in reply and "було 80 кг" in reply


async def test_weight_dash_deletes_the_latest(db, commands) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await add_user(s, 8)
        await repo.add_weight(s, 7, 90.0, recorded_at=at(7, day=1))
        await repo.add_weight(s, 7, 69.0, recorded_at=at(7))
        await repo.add_weight(s, 8, 70.0, recorded_at=at(9))  # someone else's
        await s.commit()
    assert "69 кг за 02.12" in await commands.run("weight", "-")
    async with db.session() as s:
        assert [e.kg for e in await repo.weights(s, 7)] == [90.0]
        assert len(await repo.weights(s, 8)) == 1
    await commands.run("weight", " - ")
    assert "Нема зважувань" in await commands.run("weight", "-")


# --- A2. undoing a day summary -----------------------------------------------------------


async def _post_summary(fake_bot, db, settings, *extra):
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("day_screenshot")),
            text_response(extract_json(kcal=2100)),
            text_response(day_json()),
            *extra,
        ],
    )
    await p.process(meal(20))
    return p, client


async def test_undo_as_a_reply_deletes_the_summary(db, settings, fake_bot, commands) -> None:
    await _post_summary(fake_bot, db, settings)
    async with db.session() as s:
        row = (await s.execute(select(DailySummary))).scalar_one()
    reply_id = fake_bot.sent[0]["message_id"]
    assert (row.chat_id, row.source_message_ids, row.reply_message_id) == (-100, "20", reply_id)
    assert "не твоя" in await commands.run("undo", uid=8, reply_to=reply_id)
    assert await count(db, DailySummary) == 1
    assert "2100 ккал" in await commands.run("undo", reply_to=reply_id)
    assert await count(db, DailySummary) == 0


async def test_plain_undo_takes_the_latest_of_all_three(db, commands) -> None:
    now = utcnow()
    async with db.session() as s:
        await add_user(s, 7)
        await repo.add_activity(s, workout(300, now - timedelta(minutes=30), uid=7))
        await repo.upsert_daily_summary(
            s,
            user_id=7,
            day=DAY,
            kcal=2100,
            protein_g=1,
            fat_g=1,
            carbs_g=1,
            recorded_at=now - timedelta(minutes=20),
            chat_id=-100,
        )
        await add_meal(s, 7, now - timedelta(minutes=10), 400)
        await s.commit()
        assert await repo.latest_entry(s, 7, -200, now - timedelta(hours=1)) is None
    assert "400 ккал" in await commands.run("undo")
    assert "підсумок дня за 02.12" in await commands.run("undo")
    assert "тренування" in await commands.run("undo")
    assert "Нема чого" in await commands.run("undo")


async def test_a_new_summary_forgets_the_old_ones_messages(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        first = await add_summary(s, recorded_at=at(12), chat_id=-100, source_message_ids="5")
        first.reply_message_id = 6
        await add_summary(s, recorded_at=at(17), chat_id=-100, source_message_ids="8")
        await s.commit()
        assert await repo.entry_for_message(s, -100, 6) is None
        assert await repo.entry_for_message(s, -100, 5) is None
        assert isinstance(await repo.entry_for_message(s, -100, 8), DailySummary)


async def test_revision_drops_a_summary_that_was_the_meals_screenshot(
    db, settings, fake_bot
) -> None:
    p, _ = await _post_summary(
        fake_bot,
        db,
        settings,
        text_response(classify_json("day_screenshot", "food_photo")),
        text_response(extract_json(kcal=650)),
        text_response(review_json(screenshot_matches_photo="match", macros_from="screenshot")),
    )
    await p.process(meal(20, 21, revision=2))
    assert (await count(db, DailySummary), await count(db, Meal)) == (0, 1)


async def test_revision_keeps_a_real_summary_followed_by_a_plate(db, settings, fake_bot) -> None:
    p, _ = await _post_summary(
        fake_bot,
        db,
        settings,
        text_response(classify_json("day_screenshot", "food_photo")),
        text_response(extract_json(kcal=2100)),
        text_response(review_json(kcal=500, screenshot_matches_photo="mismatch")),
    )
    await p.process(meal(20, 21, revision=2))
    assert (await count(db, DailySummary), await count(db, Meal)) == (1, 1)
