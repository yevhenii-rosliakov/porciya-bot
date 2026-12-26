"""Logging for yesterday, per-user timezones, workout corrections, big images."""

from __future__ import annotations

from datetime import date, datetime, time

import pytest
from sqlalchemy import select

from porciya_bot.backdate import split_backdate
from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity, DailySummary, Meal
from porciya_bot.meal_buffer import PhotoItem

from .fakes_anthropic import (
    activity_extract_json,
    activity_json,
    classify_json,
    day_json,
    extract_json,
    review_json,
    text_response,
)
from .helpers import add_meal, add_user
from .test_new_features import text_meal
from .test_pipeline import count, last_prompt, make_pipeline, meal
from .test_tracking_fixes import LATE, Commands, at

NOON = time(12)
YESTERDAY, TODAY = date(2026, 12, 2), date(2026, 12, 3)


@pytest.fixture
def commands(settings, db) -> Commands:
    return Commands(settings, db)


# --- B5. logging for yesterday -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("вчора 19:30 борщ", (time(19, 30), "борщ")),
        ("Вчора борщ", (NOON, "борщ")),
        ("yesterday, 9:05: eggs", (time(9, 5), "eggs")),
        ("  ВЧОРА — піца\nі пиво", (NOON, "піца\nі пиво")),
        ("вчора", (NOON, "")),
        ("вчора 25:00 борщ", (NOON, "25:00 борщ")),
        ("вчора 300 г борщу", (NOON, "300 г борщу")),
        ("вчорашній борщ", (None, "вчорашній борщ")),
        ("борщ, як вчора", (None, "борщ, як вчора")),
        ("сьогодні 19:30 борщ", (None, "сьогодні 19:30 борщ")),
        ("", (None, "")),
    ],
)
def test_split_backdate(text, expected) -> None:
    assert split_backdate([text]) == expected


def test_backdate_in_the_second_photos_caption() -> None:
    assert split_backdate(["обід", "вчора 14:00 з сиром"]) == (time(14), "обід\nз сиром")


@pytest.fixture
def now(monkeypatch):
    """10:00 in Warsaw on Dec 3; call it to move the clock."""

    def set_now(moment: datetime) -> None:
        for module in ("pipeline", "handlers.commands"):
            monkeypatch.setattr(f"porciya_bot.{module}.utcnow", lambda: moment)

    set_now(at(9, day=3))
    return set_now


async def test_meal_for_yesterday(db, settings, fake_bot, now) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await add_meal(s, 7, at(11), 777)  # yesterday
        await add_meal(s, 7, at(8, 30, day=3), 333)  # today, half an hour ago
        await s.commit()
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(review_json(kcal=600, same_meal_as_previous=True))],
    )
    await p.process(text_meal("вчора 19:30 борщ зі сметаною"))
    async with db.session() as s:
        row = (await s.execute(select(Meal).where(Meal.kcal == 600))).scalar_one()
        yesterday = await stats.daily_totals(s, 7, YESTERDAY, LATE)
        today = await stats.daily_totals(s, 7, TODAY, LATE)
    assert (row.eaten_at, row.logged_at) == (at(18, 30), at(9, day=3))
    # Nothing was replaced, whatever the reviewer said.
    assert (yesterday.kcal, today.kcal) == (1377, 333)
    prompt = last_prompt(client)
    assert '"kcal": 777' in prompt and '"previous_meal"' not in prompt
    assert "2026-12-02 19:30" in prompt and '"logged_for_yesterday"' in prompt
    assert "<caption>\nборщ зі сметаною\n</caption>" in prompt
    assert "Записав на вчора: <b>02.12, 19:30</b>" in fake_bot.sent[0]["text"]


async def test_photo_caption_for_yesterday_and_its_revision(db, settings, fake_bot, now) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(r)
            for r in (
                *(classify_json("food_photo"), review_json()),
                *(classify_json("food_photo", "meal_screenshot"), extract_json(), review_json()),
            )
        ],
    )
    first, revised = meal(1), meal(1, 2, revision=2)
    first.items[0] = revised.items[0] = PhotoItem("f1", 1, caption="Вчора")
    await p.process(first)
    await p.process(revised)
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert row.eaten_at == at(11)  # noon in Warsaw
    assert "02.12, 12:00" in fake_bot.edited[0]["text"]


async def test_yesterday_after_midnight_is_the_day_before_the_current_one(
    db, settings, fake_bot, now
) -> None:
    # 00:30 on Dec 3: /today is still Dec 2, so yesterday is Dec 1. An hour before the
    # day's start belongs to its end.
    now(at(23, 30))
    p, _ = make_pipeline(fake_bot, db, settings, [text_response(review_json())])
    await p.process(text_meal("вчора 01:30 сирок"))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert LATE.day_of(row.eaten_at) == date(2026, 12, 1)
    assert row.eaten_at == at(0, 30)


async def test_late_entry_is_added_to_yesterdays_summary_and_undone_first(
    db, settings, fake_bot, now, commands
) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await repo.upsert_daily_summary(
            s,
            user_id=7,
            day=YESTERDAY,
            kcal=1800,
            protein_g=1,
            fat_g=1,
            carbs_g=1,
            recorded_at=at(20),
            chat_id=-100,
        )
        await add_meal(s, 7, at(8, day=3), 333)
        await s.commit()
    p, _ = make_pipeline(fake_bot, db, settings, [text_response(review_json(kcal=500))])
    await p.process(text_meal("вчора борщ"))  # noon: before the summary was posted
    async with db.session() as s:
        assert (await stats.daily_totals(s, 7, YESTERDAY, LATE)).kcal == 2300
    assert "500 ккал" in await commands.run("undo")


async def test_resent_meal_stays_inside_the_summary_posted_in_between(
    db, settings, fake_bot, now
) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await add_meal(s, 7, at(8, 30, day=3), 700)
        await repo.upsert_daily_summary(
            s,
            user_id=7,
            day=TODAY,
            kcal=1500,
            protein_g=1,
            fat_g=1,
            carbs_g=1,
            recorded_at=at(8, 40, day=3),
        )
        await s.commit()
    p, _ = make_pipeline(
        fake_bot, db, settings, [text_response(review_json(kcal=650, same_meal_as_previous=True))]
    )
    await p.process(text_meal())
    async with db.session() as s:
        assert (await stats.daily_totals(s, 7, TODAY, LATE)).kcal == 1500


async def test_workout_and_day_summary_for_yesterday(db, settings, fake_bot, now) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(r)
            for r in (
                *(classify_json("activity_screenshot"), activity_extract_json(), activity_json()),
                *(classify_json("day_screenshot"), extract_json(kcal=2100), day_json()),
            )
        ],
    )
    gym, day = meal(1, token="gym"), meal(2, token="day")
    gym.items[0] = PhotoItem("f1", 1, caption="вчора 18:00")
    day.items[0] = PhotoItem("f2", 2, caption="вчора")
    await p.process(gym)
    await p.process(day)
    async with db.session() as s:
        workout = (await s.execute(select(Activity))).scalar_one()
        summary = (await s.execute(select(DailySummary))).scalar_one()
    assert (workout.done_at, workout.logged_at) == (at(17), at(9, day=3))
    assert (summary.date, summary.recorded_at) == (YESTERDAY, at(9, day=3))
    assert "<b>02.12, 18:00</b>" in fake_bot.sent[0]["text"]
    assert fake_bot.sent[1]["text"].endswith("<b>02.12</b>")


async def test_eat_yesterday_without_food_shows_usage(commands, db) -> None:
    assert "/eat вчора 19:30" in await commands.run("eat", "вчора 19:30")
    assert await count(db, Meal) == 0
