"""The group's leaderboard and what the bot posts on its own."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from porciya_bot.analyzer import Analyzer, Prompts
from porciya_bot.db import repo
from porciya_bot.db.models import ScheduledPost, UsageEvent, utcnow
from porciya_bot.formatting import format_top
from porciya_bot.llm import LLMClient, ModelRouter
from porciya_bot.ratelimit import Quota
from porciya_bot.scheduler import MAX_ATTEMPTS, Scheduler

from .conftest import ROOT, make_settings
from .fakes_anthropic import FakeClient, api_error, text_response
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


# --- B4. scheduled posts -------------------------------------------------------------------

SATURDAY_9PM = datetime(2026, 12, 12, 20, 0)  # UTC
SUNDAY_9PM = SATURDAY_9PM + timedelta(days=1)


class Harness:
    """A scheduler with a movable clock that records what it sends."""

    def __init__(self, db, settings, responses=(), **quota) -> None:
        self.db, self.settings = db, settings
        self.client = FakeClient([text_response(r) if isinstance(r, str) else r for r in responses])
        self.quota = Quota(db, per_hour=1, tz=settings.tz, **quota)
        self.sent: list[tuple[int, str]] = []
        self.broken = False
        self.now = SATURDAY_9PM
        self.restart()

    def restart(self) -> None:
        analyzer = Analyzer(
            LLMClient(self.client, ModelRouter(self.settings)),  # type: ignore[arg-type]
            Prompts.load(ROOT / "prompts"),
        )
        self.scheduler = Scheduler(
            self.db, self.settings, analyzer, self.quota, self._send, clock=lambda: self.now
        )

    async def _send(self, chat_id: int, text: str) -> int | None:
        if self.broken:
            return None
        self.sent.append((chat_id, text))
        return len(self.sent)

    async def tick(self, now: datetime | None = None) -> list[tuple[int, str]]:
        """What this tick sent."""
        self.now = now or self.now
        before = len(self.sent)
        await self.scheduler.tick()
        return self.sent[before:]


async def seed_group(db) -> None:
    """Оля (with targets) and Петро (without) log on Saturday the 12th in chat -100."""
    async with db.session() as s:
        olya = await add_user(s, 1, name="Оля")
        olya.height_cm, olya.sex, olya.age = 180, "male", 30
        await repo.add_weight(s, 1, 90.0, recorded_at=datetime(2026, 12, 1, 8))
        await add_day(s, 1, 12)
        await add_user(s, 2, name="Петро")
        await repo.add_weight(s, 2, 95.0, recorded_at=datetime(2026, 12, 11, 8))
        petro = await repo.get_user(s, 2)
        petro.special_condition = "medical"  # no protein target
        await add_meal(s, 2, datetime(2026, 12, 12, 12), 450)
        await add_user(s, 3, name="Вчорашній")
        await add_day(s, 3, 11)
        await s.commit()


async def test_digest_goes_out_once_at_the_hour(db, settings) -> None:
    await seed_group(db)
    h = Harness(db, settings)
    assert await h.tick(SATURDAY_9PM - timedelta(minutes=1)) == []
    ((chat_id, text),) = await h.tick(SATURDAY_9PM)
    # Nothing was logged in -200, the other allowed group.
    assert chat_id == -100
    assert "12.12" in text and "Вчорашній" not in text
    assert "<b>Оля</b> — 2000 з 2256 ккал · Б 120 з 122 г" in text
    assert "<b>Петро</b> — 450 ккал · Б 10 г" in text
    assert await h.tick(SATURDAY_9PM + timedelta(minutes=1)) == []
    h.restart()
    assert await h.tick(SATURDAY_9PM + timedelta(minutes=2)) == []


async def test_digest_shows_what_today_shows(db, settings, commands, monkeypatch) -> None:
    await seed_group(db)
    async with db.session() as s:
        await repo.add_activity(s, workout(400, datetime(2026, 12, 12, 16), uid=1))
        await s.commit()
    h = Harness(db, settings)
    ((_, digest),) = await h.tick()
    monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: SATURDAY_9PM)
    today = await commands.run("today", uid=1)
    target = re.search(r"Норма ≈ (\d+)", today).group(1)
    assert f"2000 з {target} ккал" in digest and target == "2456"  # + half the workout


async def test_a_post_missed_while_down_is_sent_until_the_day_ends(db, settings) -> None:
    await seed_group(db)
    # Back at 01:30, still Saturday for the bot.
    assert len(await Harness(db, settings).tick(datetime(2026, 12, 13, 0, 30))) == 1
    async with db.session() as s:
        await s.execute(delete(ScheduledPost))
        await s.commit()
    assert await Harness(db, settings).tick(datetime(2026, 12, 13, 9)) == []


async def test_no_digest_when_nobody_logged_not_even_later(db, settings) -> None:
    h = Harness(db, settings)
    assert await h.tick() == []
    await seed_group(db)
    assert await h.tick(SATURDAY_9PM + timedelta(hours=1)) == []


async def test_undelivered_post_is_retried_then_given_up(db, settings) -> None:
    await seed_group(db)
    h = Harness(db, settings)
    h.broken = True
    await h.tick()
    h.broken = False
    assert len(await h.tick()) == 1
    # A chat that never works stops being tried.
    h = Harness(db, settings, ["Коментар."])
    h.broken = True
    for _ in range(MAX_ATTEMPTS + 5):
        await h.tick(SUNDAY_9PM)
    assert len(h.client.messages.calls) == 1  # the comment is paid for once
    h.broken = False
    assert await h.tick() == []


async def test_weekly_recap_replaces_the_sunday_digest(db, settings) -> None:
    await seed_group(db)
    h = Harness(db, settings, ["Оля тримається 💪"], daily_cap=5)
    ((chat_id, text),) = await h.tick(SUNDAY_9PM)
    assert chat_id == -100
    assert "<b>Оля</b>" in text and "🥇 <b>Вчорашній</b>" in text
    assert text.endswith("Оля тримається 💪")
    # Оля weighed in on Dec 1; Петро two days ago; Вчорашній never.
    stale = next(line for line in text.split("\n") if line.startswith("⚖️"))
    assert "Оля" in stale and "Петро" not in stale and "Вчорашній" not in stale
    assert "кг" not in text and "90" not in text
    call = h.client.messages.calls[0]
    assert call["model"] == settings.model_reply
    assert "коментар до підсумку тижня" in call["system"][0]["text"]
    prompt = call["messages"][0]["content"][0]["text"]
    assert '"name": "Оля"' in prompt and "weight" not in prompt
    async with db.session() as s:
        assert list((await s.execute(select(UsageEvent.kind))).scalars()) == ["recap"]
    assert await h.tick() == []


async def test_recap_without_a_comment_posts_the_table(db, settings) -> None:
    await seed_group(db)
    h = Harness(db, settings, [api_error(503)])
    ((_, text),) = await h.tick(SUNDAY_9PM)
    assert "<b>Оля</b>" in text and "⚖️" in text
    # The daily cap is used up: no call at all.
    async with db.session() as s:
        await s.execute(delete(ScheduledPost))
        s.add(UsageEvent(user_id=1, chat_id=-100, kind="meal", created_at=utcnow()))
        await s.commit()
    capped = Harness(db, settings, daily_cap=1)
    assert len(await capped.tick(SUNDAY_9PM)) == 1 and capped.client.messages.calls == []


async def test_remind_off_leaves_a_person_out(db, settings, commands) -> None:
    await seed_group(db)
    assert "🔕" in await commands.run("remind", "off", uid=1)
    ((_, digest),) = await Harness(db, settings).tick()
    ((_, recap),) = await Harness(db, settings, ["Ок."]).tick(SUNDAY_9PM)
    assert "Оля" not in digest and "Оля" not in recap
    assert "Оля" in await commands.run("top")  # only the bot's own posts
    assert "/remind on" in await commands.run("remind", "maybe", uid=1)
    assert "🔔" in await commands.run("remind", "ON", uid=1)
    async with db.session() as s:
        await s.execute(delete(ScheduledPost))
        await s.commit()
    ((_, digest),) = await Harness(db, settings).tick()
    assert "Оля" in digest


async def test_each_post_can_be_turned_off(db, tmp_path) -> None:
    def due(now: datetime, **kw):
        return Scheduler(None, make_settings(tmp_path, **kw), None, None, None).due(now)  # type: ignore[arg-type]

    saturday, sunday = date(2026, 12, 12), date(2026, 12, 13)
    assert due(SATURDAY_9PM) == ("digest", saturday)
    assert due(SUNDAY_9PM) == ("recap", sunday)
    assert due(SUNDAY_9PM, weekly_recap_enabled=False) == ("digest", sunday)
    assert due(SATURDAY_9PM, evening_digest_enabled=False) is None
    assert due(SUNDAY_9PM, evening_digest_enabled=False) == ("recap", sunday)
    assert due(SATURDAY_9PM, weekly_recap_weekday="Saturday") == ("recap", saturday)
    # An hour after midnight is still the same evening.
    late = {"evening_digest_hour": 1}
    assert due(SATURDAY_9PM, **late) is None
    assert due(datetime(2026, 12, 13, 0, 0), **late) == ("digest", saturday)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, weekly_recap_weekday="funday")


async def test_shutdown_lets_a_post_in_progress_be_recorded(db, settings) -> None:
    await seed_group(db)
    h = Harness(db, settings)
    sending = asyncio.Event()

    async def slow_send(chat_id: int, text: str) -> int:
        sending.set()
        await asyncio.sleep(0.05)
        return 1

    h.scheduler._send = slow_send
    h.scheduler.start()
    await sending.wait()
    await h.scheduler.aclose(grace=2)
    async with db.session() as s:
        assert await repo.last_scheduled_day(s, -100, "digest") == date(2026, 12, 12)
