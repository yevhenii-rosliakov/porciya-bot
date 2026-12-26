"""Day summaries, /undo, weigh-ins, the logical day, quota refunds, shutdown, long replies."""

from __future__ import annotations

import inspect
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiohttp import ClientError
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from porciya_bot.clock import DayClock
from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity, DailySummary, Meal, UsageEvent, utcnow
from porciya_bot.formatting import format_today
from porciya_bot.handlers.commands import build_router
from porciya_bot.maintenance import observed_maintenance
from porciya_bot.migrate import upgrade_to_head
from porciya_bot.ratelimit import Quota
from porciya_bot.split import message_length, split_html

from .conftest import ROOT
from .fakes_anthropic import (
    api_error,
    classify_json,
    day_json,
    extract_json,
    review_json,
    text_response,
)
from .helpers import add_meal, add_user
from .test_new_features import text_meal
from .test_pipeline import count, make_pipeline, meal

CLOCK = DayClock(ZoneInfo("Europe/Warsaw"))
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
        day = await stats.daily_totals(s, 1, DAY, CLOCK)
        ranged = dict(await stats.range_totals(s, 1, date(2026, 12, 1), DAY, CLOCK))[DAY]
        without = await stats.daily_totals(s, 1, DAY, CLOCK, exclude_meal_id=late.id)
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
        day = await stats.daily_totals(s, 1, DAY, CLOCK)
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
        day = await stats.daily_totals(s, 1, DAY, CLOCK)
    assert (day.kcal, day.burned_kcal, day.after_summary) == (2000, 350, 0)


async def test_a_new_summary_absorbs_what_was_logged_before_it(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_summary(s, recorded_at=at(12), kcal=1000)
        await add_meal(s, 1, at(14), 400)
        await add_summary(s, recorded_at=at(17), kcal=1400)
        await s.commit()
        assert (await stats.daily_totals(s, 1, DAY, CLOCK)).kcal == 1400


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
        assert (await stats.daily_totals(s, 7, DAY, CLOCK)).kcal == 2100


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


# --- A4. the day starts at SUMMARY_CUTOFF_HOUR -------------------------------------------

LATE = DayClock(ZoneInfo("Europe/Warsaw"), 4)


def test_day_clock_bounds_and_membership_agree() -> None:
    assert LATE.bounds(DAY) == (at(3), at(3, day=3))
    assert LATE.day_of(at(23, 30)) == DAY  # 00:30 on Dec 3
    assert LATE.day_of(at(2, 59, day=3)) == DAY
    assert LATE.day_of(at(3, day=3)) == date(2026, 12, 3)
    # Around both DST switches every moment is in exactly the day whose bounds hold it.
    for start_hour in (0, 2, 3, 4):
        clock = DayClock(ZoneInfo("Europe/Warsaw"), start_hour)
        for switch in (datetime(2026, 3, 28, 12), datetime(2026, 10, 24, 12)):
            for quarter in range(48 * 4):
                moment = switch + timedelta(minutes=15 * quarter)
                start, end = clock.bounds(clock.day_of(moment))
                assert start <= moment < end


async def test_late_night_meal_counts_for_the_evening(
    db, settings, fake_bot, commands, monkeypatch
) -> None:
    p, client = make_pipeline(fake_bot, db, settings, [text_response(review_json(kcal=300))])
    async with db.session() as s:
        await add_user(s, 7)
        await add_meal(s, 7, at(18), 700)
        await repo.add_activity(s, workout(200, at(23, 10), uid=7))  # 00:10 local
        await s.commit()
    half_past_midnight = at(23, 30)
    monkeypatch.setattr("porciya_bot.pipeline.utcnow", lambda: half_past_midnight)
    await p.process(text_meal())
    # The reviewer saw the evening's totals, not an empty new day.
    assert '"kcal": 700' in client.messages.calls[0]["messages"][0]["content"][-1]["text"]
    monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: half_past_midnight)
    today = await commands.run("today")
    assert "1000 ккал" in today and "Спалено: 200" in today
    assert "Ср 02.12 — 1000 ккал" in await commands.run("week")
    monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: at(9, day=3))
    assert "нічого не записано" in await commands.run("today")
    async with db.session() as s:
        ranged = dict(await stats.range_totals(s, 7, DAY, date(2026, 12, 3), LATE))
    assert (ranged[DAY].kcal, ranged[date(2026, 12, 3)].kcal) == (1000, 0)


async def test_meal_after_a_midnight_summary_is_added_to_the_same_day(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await add_summary(s, recorded_at=at(23, 10))  # 00:10, counted for Dec 2
        await add_meal(s, 1, at(23, 50), 250)
        await s.commit()
        assert (await stats.daily_totals(s, 1, DAY, LATE)).kcal == 2250


async def test_weigh_in_after_midnight_replaces_the_evenings(db, commands, monkeypatch) -> None:
    monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: at(21))
    await commands.run("weight", "80")
    monkeypatch.setattr("porciya_bot.handlers.commands.utcnow", lambda: at(23, 30))
    assert "було 80 кг" in await commands.run("weight", "81")


async def test_maintenance_window_uses_the_logical_day(db) -> None:
    """14 days whose second meal is always at 01:00: complete only with a 04:00 start."""
    today = date(2026, 12, 17)
    async with db.session() as s:
        u = await add_user(s, 1)
        u.age, u.height_cm, u.sex = 30, 180, "male"
        for back in range(1, 15):
            evening = datetime(2026, 12, 17, 18) - timedelta(days=back)
            await add_meal(s, 1, evening, 1250)
            await add_meal(s, 1, evening + timedelta(hours=6), 1250)
        for back in (28, 20, 12, 5):
            await repo.add_weight(s, 1, 90, recorded_at=at(7, day=17) - timedelta(days=back))
        await s.commit()
        entries = await repo.weights(s, 1)
        assert await observed_maintenance(s, u, entries, today, LATE) == 2500
        # From midnight the first of those days has one meal: 13 complete days, too few.
        assert await observed_maintenance(s, u, entries, today, CLOCK) is None


# --- A5. quota ---------------------------------------------------------------------------


async def usage(db) -> list[str]:
    async with db.session() as s:
        return list((await s.execute(select(UsageEvent.kind).order_by(UsageEvent.id))).scalars())


OK_REVIEW = (classify_json("food_photo"), review_json())


async def test_claude_failure_gives_the_use_back(db, settings, fake_bot) -> None:
    responses = [api_error(503), *map(text_response, OK_REVIEW)]
    p, _ = make_pipeline(fake_bot, db, settings, responses, limit=1)
    await p.process(meal(1, token="a"))
    assert await usage(db) == []
    await p.process(meal(2, token="b"))  # still allowed with a limit of 1
    assert await count(db, Meal) == 1 and await usage(db) == ["meal"]


@pytest.mark.parametrize(
    "error",
    [
        TelegramBadRequest(method=None, message="file is too big"),  # type: ignore[arg-type]
        ClientError("connection reset"),
        TimeoutError(),
    ],
)
async def test_download_failure_gives_the_use_back(
    db, settings, fake_bot, monkeypatch, error
) -> None:
    async def download(*args, **kwargs):
        raise error

    monkeypatch.setattr(fake_bot, "download", download)
    p, _ = make_pipeline(fake_bot, db, settings, [])
    await p.process(meal(1))
    assert await usage(db) == []
    assert "завантажити" in fake_bot.sent[0]["text"]


async def test_unusable_image_gives_the_use_back(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(fake_bot, db, settings, [])
    await p.process(meal(1, media_type="image/heic"))
    assert await usage(db) == []


async def test_follow_up_photo_counts_only_toward_the_daily_cap(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(fake_bot, db, settings, [text_response(r) for r in OK_REVIEW * 2], limit=1)
    await p.process(meal(1))
    await p.process(meal(1, 2, revision=2))
    assert len(fake_bot.edited) == 1 and await usage(db) == ["meal", "meal_rev"]
    await p.process(meal(3, token="other"))
    assert "⏳" in fake_bot.sent[-1]["text"]  # the limit still holds for a new meal
    p.quota.daily_cap = 2
    await p.process(meal(1, 2, 4, revision=3))
    assert "денний ліміт" in fake_bot.sent[-1]["text"]


async def test_follow_up_to_a_refused_meal_is_not_a_free_pass(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot, db, settings, [text_response(r) for r in OK_REVIEW], limit=1
    )
    await p.process(meal(1, token="a"))
    await p.process(meal(2, token="b"))
    await p.process(meal(2, 3, token="b", revision=2))
    assert len(client.messages.calls) == 2 and await usage(db) == ["meal"]


async def test_give_back_removes_one_use_of_that_kind(db) -> None:
    q = Quota(db, per_hour=5)
    for kind in ("meal", "meal", "chat"):
        await q.take(1, -100, kind)
    await q.take(2, -100, "meal")
    await q.give_back(1, -100, "meal")
    assert await usage(db) == ["meal", "chat", "meal"]


# --- A7. replies over Telegram's limit -----------------------------------------------------


def test_split_keeps_short_text_as_is() -> None:
    assert split_html("рядок\n<b>ще</b>") == ["рядок\n<b>ще</b>"]
    # Tags aren't counted, an entity is one character.
    assert len(split_html("<b>a</b>" * 4096)) == 1
    assert len(split_html("&amp;" * 4096)) == 1


def test_split_at_line_boundaries() -> None:
    lines = [f"{i} " + "ж" * 90 for i in range(100)]
    parts = split_html("\n".join(lines))
    assert len(parts) == 3 and all(message_length(p) <= 4096 for p in parts)
    assert "\n".join(parts).split("\n") == lines


def test_split_counts_emoji_as_two() -> None:
    parts = split_html("\n".join(["🍽" * 100] * 30))  # 3000 characters, 6000 for Telegram
    assert len(parts) == 2 and all(message_length(p) <= 4096 for p in parts)


def test_split_reopens_tags_and_never_cuts_markup() -> None:
    parts = split_html("<b><i>" + "\n".join(["a&lt;b"] * 30) + "</i></b>\nкінець", limit=50)
    assert len(parts) > 1
    for part in parts:
        assert message_length(part) <= 50
        assert part.count("<b>") == part.count("</b>") and part.count("<i>") == part.count("</i>")
        assert "&" not in part.replace("&lt;", "")
    assert parts[1].startswith("<b><i>a&lt;b")


def test_split_one_endless_line() -> None:
    parts = split_html("слово " * 1000)
    assert len(parts) == 2 and all(p.startswith("слово") for p in parts)
    assert "".join(parts) == "слово " * 1000
    unbroken = split_html("🍽" * 5000)
    assert "".join(unbroken) == "🍽" * 5000
    assert all(message_length(p) <= 4096 for p in unbroken)


async def test_long_review_is_split_and_edited_by_its_first_part(
    db, settings, fake_bot, commands
) -> None:
    def long_review(word: str, lines: int) -> str:
        return review_json(reply_text="\n".join([f"{word} " + "ж" * 90] * lines))

    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(r)
            for r in (
                *(classify_json("food_photo"), long_review("перший", 80)),
                *(classify_json("food_photo", "food_photo"), long_review("другий", 60)),
            )
        ],
    )
    await p.process(meal(1))
    first, second = fake_bot.sent
    assert first["reply_parameters"].message_id == 1 and second["reply_parameters"] is None
    assert "Білки" in second["text"] and "Білки" not in first["text"]
    async with db.session() as s:
        assert (await s.execute(select(Meal))).scalar_one().reply_message_id == first["message_id"]
    # The revision edits the first message and replaces the rest.
    await p.process(meal(1, 2, revision=2))
    assert fake_bot.edited[0]["message_id"] == first["message_id"]
    assert fake_bot.deleted == [second["message_id"]]
    assert len(fake_bot.sent) == 3 and "другий" in fake_bot.sent[2]["text"]
    await commands.run("undo", reply_to=first["message_id"])
    assert await count(db, Meal) == 0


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
