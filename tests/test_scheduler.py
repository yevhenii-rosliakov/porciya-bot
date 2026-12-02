from __future__ import annotations

import random
from datetime import date, datetime

from porciya_bot import i18n
from porciya_bot.db import repo
from porciya_bot.scheduler import RECAP_JOB, REMINDER_JOB, send_recaps, send_reminders

from .fakes_anthropic import FakeClient, api_error, text_response
from .helpers import add_meal, add_user

# 21:00 local in Warsaw on Dec 10 == 20:00 UTC
NOW = datetime(2026, 12, 10, 20, 0)


async def _seed(db) -> None:
    async with db.session() as s:
        await add_user(s, 1, name="Оля")  # active, no summary -> reminded
        await add_user(s, 2, name="Петро")  # active, sent summary -> not reminded
        await add_user(s, 3, name="Ліна")  # last meal 10 days ago -> not reminded
        await add_user(s, 4, name="Іван", chat_id=-200)  # other chat
        await add_meal(s, 1, datetime(2026, 12, 5, 12, 0))
        await add_meal(s, 2, datetime(2026, 12, 10, 12, 0))
        await add_meal(s, 3, datetime(2026, 11, 30, 12, 0))
        await add_meal(s, 4, datetime(2026, 12, 10, 12, 0), chat_id=-200)
        await repo.upsert_daily_summary(
            s, user_id=2, day=date(2026, 12, 10), kcal=1800, protein_g=1, fat_g=1, carbs_g=1
        )
        await s.commit()


async def test_reminder_targets_only_active_without_summary(db, settings, fake_bot) -> None:
    await _seed(db)
    sent = await send_reminders(fake_bot, db, settings, now_utc=NOW, rng=random.Random(1))
    assert sent == {-100: True, -200: True}
    by_chat = {m["chat_id"]: m["text"] for m in fake_bot.sent}
    assert 'href="tg://user?id=1"' in by_chat[-100]
    assert "id=2" not in by_chat[-100] and "id=3" not in by_chat[-100]
    assert 'href="tg://user?id=4"' in by_chat[-200]


async def test_reminder_is_idempotent(db, settings, fake_bot) -> None:
    await _seed(db)
    await send_reminders(fake_bot, db, settings, now_utc=NOW)
    again = await send_reminders(fake_bot, db, settings, now_utc=NOW)
    assert again == {-100: False, -200: False}
    assert len(fake_bot.sent) == 2
    async with db.session() as s:
        assert await repo.job_last_sent(s, REMINDER_JOB, -100) == date(2026, 12, 10)
    # Next day it posts again.
    nxt = await send_reminders(fake_bot, db, settings, now_utc=NOW.replace(day=11))
    assert nxt[-100] is True


async def test_reminder_skips_chat_with_nobody_to_remind(db, settings, fake_bot) -> None:
    sent = await send_reminders(fake_bot, db, settings, now_utc=NOW)
    assert sent == {-100: False, -200: False}
    assert fake_bot.sent == []
    async with db.session() as s:  # still marked so a restart won't post late
        assert await repo.job_last_sent(s, REMINDER_JOB, -100) == date(2026, 12, 10)


async def test_recap_uses_model_and_is_idempotent(db, settings, fake_bot) -> None:
    from porciya_bot.analyzer import Analyzer

    await _seed(db)
    client = FakeClient([text_response("<b>Тиждень огонь</b>"), api_error(500)])
    analyzer = Analyzer(client, model="m", max_tokens=800, system_prompt="s", recap_prompt="r")  # type: ignore[arg-type]
    sent = await send_recaps(fake_bot, db, settings, analyzer, now_utc=NOW)
    assert sent == {-100: True, -200: True}
    texts = {m["chat_id"]: m["text"] for m in fake_bot.sent}
    assert texts[-100] == "<b>Тиждень огонь</b>"
    # model failed -> template fallback (one of the header variants + the leaderboards)
    assert any(h in texts[-200] for h in i18n.variants("recap.header", "uk"))
    assert "Рейтинги за тиждень" in texts[-200]
    assert "Іван" in texts[-200]
    again = await send_recaps(fake_bot, db, settings, analyzer, now_utc=NOW)
    assert again == {-100: False, -200: False}
    async with db.session() as s:
        assert await repo.job_last_sent(s, RECAP_JOB, -200) == date(2026, 12, 10)
