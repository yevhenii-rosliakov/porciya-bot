"""The group's leaderboard and what the bot posts on its own."""

from __future__ import annotations

from datetime import datetime

import pytest

from porciya_bot.db import repo
from porciya_bot.formatting import format_top

from .helpers import add_meal, add_user
from .test_tracking_fixes import Commands, workout

# Saturday, 20:00 in Warsaw.
NOW = datetime(2026, 12, 12, 19, 0)


@pytest.fixture
def commands(settings, db, monkeypatch) -> Commands:
    monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: NOW)
    return Commands(settings, db)


async def add_day(session, uid: int, day: int, *, protein: int = 60, score: int = 7, **kw) -> None:
    """Two 1000 kcal meals: a complete day."""
    for hour in (11, 17):
        m = await add_meal(session, uid, datetime(2026, 12, day, hour), 1000, score=score, **kw)
        m.protein_g = protein


# --- B2. /top ------------------------------------------------------------------------------


async def test_top_ranks_people_who_logged_in_this_chat(db, commands) -> None:
    async with db.session() as s:
        olya = await add_user(s, 1, name="Оля <3")
        olya.height_cm, olya.sex, olya.age = 180, "male", 30
        await repo.add_weight(s, 1, 77.7)  # protein target 109 g
        await add_day(s, 1, 10, protein=60)
        await add_day(s, 1, 11, protein=40)
        await add_day(s, 1, 12, protein=60)
        await repo.add_activity(s, workout(300, datetime(2026, 12, 11, 8), uid=1))
        await add_user(s, 2, name="Петро")
        await add_day(s, 2, 12, score=3, junk=True)
        await add_user(s, 3, name="Чужий")
        await add_day(s, 3, 12, chat_id=-200)
        await add_user(s, 4, name="Давній")
        await add_day(s, 4, 5)  # Dec 5 is the eighth day back
        await s.commit()
    text = await commands.run("top")
    assert "🥇 <b>Оля &lt;3</b>\n📅 3 · 🥩 2 · ⭐ 7.0 · 🍟 0 · 🏋️ 1" in text
    # No weight, so no protein target.
    assert "🥈 <b>Петро</b>\n📅 1 · 🥩 — · ⭐ 3.0 · 🍟 2 · 🏋️ 0" in text
    assert "Чужий" not in text and "Давній" not in text
    assert "77" not in text and "кг" not in text


# --- B3. scores in /week -------------------------------------------------------------------


async def test_week_shows_the_average_score_and_junk_count(db, commands) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await add_day(s, 7, 10, score=8)
        await add_meal(s, 7, datetime(2026, 12, 11, 12), 900, score=2, junk=True)
        await s.commit()
    assert "Середня оцінка страв: 6.0/10 · фастфуду й солодкого: 1" in await commands.run("week")


async def test_week_without_meals_has_no_score(db, commands) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await repo.add_activity(s, workout(300, datetime(2026, 12, 11, 8), uid=7))
        await s.commit()
    text = await commands.run("week")
    assert "Тренувань: 1" in text and "оцінка" not in text


async def test_top_with_nobody(commands) -> None:
    assert (await commands.run("top")).startswith("📭")
    assert format_top([], "en").startswith("📭")
