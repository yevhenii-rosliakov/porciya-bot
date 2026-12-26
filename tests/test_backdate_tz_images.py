"""Logging for yesterday, per-user timezones, workout corrections, big images."""

from __future__ import annotations

import base64
import io
import json
import random
from datetime import date, datetime, time

import pytest
from PIL import Image
from sqlalchemy import select

from porciya_bot.backdate import split_backdate
from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity, DailySummary, Meal
from porciya_bot.images import shrink
from porciya_bot.meal_buffer import PhotoItem
from porciya_bot.pipeline import MAX_IMAGE_BYTES
from porciya_bot.profile import parse_timezone

from .fakes_anthropic import (
    activity_extract_json,
    activity_json,
    api_error,
    classify_json,
    day_json,
    extract_json,
    review_json,
    text_response,
)
from .helpers import add_meal, add_user
from .test_chat import BOT, msg
from .test_group import Harness
from .test_new_features import responder, text_meal
from .test_pipeline import count, last_prompt, make_pipeline, meal
from .test_tracking_fixes import LATE, Commands, at, workout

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
        gym_row = (await s.execute(select(Activity))).scalar_one()
        summary = (await s.execute(select(DailySummary))).scalar_one()
    assert (gym_row.done_at, gym_row.logged_at) == (at(17), at(9, day=3))
    assert (summary.date, summary.recorded_at) == (YESTERDAY, at(9, day=3))
    assert "<b>02.12, 18:00</b>" in fake_bot.sent[0]["text"]
    assert fake_bot.sent[1]["text"].endswith("<b>02.12</b>")


async def test_eat_yesterday_without_food_shows_usage(commands, db) -> None:
    assert "/eat вчора 19:30" in await commands.run("eat", "вчора 19:30")
    assert await count(db, Meal) == 0


# --- B6. /age -, /tz -----------------------------------------------------------------------


async def test_age_dash_clears_the_age(db, commands) -> None:
    await commands.run("age", "32")
    assert "Стер" in await commands.run("age", "-")
    async with db.session() as s:
        assert (await repo.get_user(s, 7)).age is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Europe/Kyiv", "Europe/Kyiv"),
        ("europe/kyiv", "Europe/Kyiv"),
        ("America/New York", "America/New_York"),
        ("Europe", None),
        ("../etc/passwd", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_timezone(raw, expected) -> None:
    assert parse_timezone(raw) == expected


async def test_users_timezone_moves_their_day(db, settings, fake_bot, now, commands) -> None:
    # 05:30 UTC on Dec 3: Dec 3 in Warsaw, still the evening of Dec 2 in New York.
    now(at(5, 30, day=3))
    async with db.session() as s:
        await add_user(s, 7)
        await add_meal(s, 7, at(20), 700)
        await s.commit()
    assert "нічого не записано" in await commands.run("today")
    assert "/tz Europe/Kyiv" in await commands.run("tz", "Mars/Olympus")
    await commands.run("tz", "america/new_york")
    assert "700 ккал" in await commands.run("today")
    assert "Ср 02.12 — 700 ккал" in await commands.run("week")
    assert "America/New_York" in await commands.run("profile")
    p, client = make_pipeline(fake_bot, db, settings, [text_response(review_json())])
    await p.process(text_meal())
    prompt = last_prompt(client)
    assert '"kcal": 700' in prompt and "2026-12-03 00:30" in prompt
    await commands.run("tz", "-")
    assert "850 ккал" in await commands.run("today")  # only the meal just logged


def test_unknown_stored_timezone_falls_back_to_the_bots(settings) -> None:
    assert settings.clock_for("Gone/Zone") == settings.clock == settings.clock_for(None)


async def test_digest_uses_each_persons_day(db, settings) -> None:
    async with db.session() as s:
        for uid, name, zone in ((1, "Оля", None), (2, "Ніна", "Asia/Tokyo")):
            (await add_user(s, uid, name=name)).timezone = zone
            # 18:00 in Warsaw, 02:00 (still the same day) in Tokyo.
            await add_meal(s, uid, datetime(2026, 12, 12, 17), 500)
        await s.commit()
    # At 21:00 in Warsaw a new day has begun in Tokyo (05:00).
    ((_, text),) = await Harness(db, settings).tick()
    assert "Оля" in text and "Ніна" not in text


# --- B6. correcting a workout --------------------------------------------------------------


async def _workout_with_review(db, uid: int = 7) -> int:
    async with db.session() as s:
        await add_user(s, uid)
        row = workout(420, at(11), uid=uid)
        row.description, row.minutes, row.reply_message_id = "біг", 60, 10
        await repo.add_activity(s, row)
        await s.commit()
        return row.id


def fixed_workout(**kw) -> str:
    data = {
        "is_correction": True,
        "description": "біг",
        "minutes": 40,
        "kcal_burned": 280,
        "reply_text": "Ок, 40 хвилин.",
    }
    return json.dumps(data | kw, ensure_ascii=False)


async def test_reply_corrects_own_workout(db, settings, fake_bot) -> None:
    row_id = await _workout_with_review(db)
    r, client = responder(fake_bot, db, settings, [text_response(fixed_workout())])
    await r.respond(msg("там було 40 хвилин", reply_to=msg("Залізо", user=BOT, mid=10)))
    call = client.messages.calls[0]
    assert call["model"] == settings.model_correct
    assert "поправка до тренування" in call["system"][0]["text"]
    assert '"kcal_burned": 420' in call["messages"][0]["content"][0]["text"]
    async with db.session() as s:
        row = await s.get(Activity, row_id)
    assert (row.minutes, row.kcal_burned) == (40, 280)
    assert "було 420 → тепер <b>280 ккал</b> · 40 хв" in fake_bot.sent[0]["text"]


@pytest.mark.parametrize(
    ("owner", "response"),
    [
        (7, text_response(fixed_workout(is_correction=False, kcal_burned=0))),
        (8, text_response("Це не твоє тренування")),
        (7, api_error()),
        (7, text_response("не json")),
    ],
)
async def test_workout_stays_without_a_correction(db, settings, fake_bot, owner, response) -> None:
    row_id = await _workout_with_review(db, uid=owner)
    r, _ = responder(fake_bot, db, settings, [response])
    await r.respond(msg("та ну", reply_to=msg("Залізо", user=BOT, mid=10)))
    async with db.session() as s:
        assert (await s.get(Activity, row_id)).kcal_burned == 420
    assert len(fake_bot.sent) == 1


# --- B6. big images ------------------------------------------------------------------------


def noise(size: tuple[int, int], fmt: str, mode: str = "RGB", **kw) -> bytes:
    channels = len(mode)
    image = Image.frombytes(mode, size, random.Random(1).randbytes(size[0] * size[1] * channels))
    out = io.BytesIO()
    image.save(out, fmt, **kw)
    return out.getvalue()


async def test_big_image_is_downscaled_and_reviewed(db, settings, fake_bot, monkeypatch) -> None:
    big = noise((1600, 1400), "PNG")
    assert len(big) > MAX_IMAGE_BYTES

    async def download(*args, **kwargs):
        return io.BytesIO(big)

    monkeypatch.setattr(fake_bot, "download", download)
    responses = [text_response(classify_json("food_photo")), text_response(review_json())]
    p, client = make_pipeline(fake_bot, db, settings, responses)
    await p.process(meal(1, media_type="image/png"))
    content = client.messages.calls[0]["messages"][0]["content"]
    source = next(b["source"] for b in content if b["type"] == "image")
    sent = base64.b64decode(source["data"])
    assert source["media_type"] == "image/jpeg" and len(sent) <= MAX_IMAGE_BYTES
    assert Image.open(io.BytesIO(sent)).format == "JPEG"
    assert await count(db, Meal) == 1


def test_shrink_keeps_rotation_and_flattens_transparency() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # rotated 90°
    sideways = shrink(noise((300, 200), "JPEG", exif=exif), 10**6)
    assert sideways and Image.open(io.BytesIO(sideways)).size == (200, 300)
    out = io.BytesIO()
    Image.new("RGBA", (50, 50), (0, 0, 0, 0)).save(out, "PNG")
    flat = shrink(out.getvalue(), 10**6)
    assert flat and Image.open(io.BytesIO(flat)).getpixel((25, 25)) == (255, 255, 255)


def test_shrink_gives_up_cleanly(monkeypatch) -> None:
    picture = noise((300, 200), "PNG")
    assert shrink(b"not an image", 10**6) is None
    assert shrink(picture[:2000], 10**6) is None  # cut off
    assert shrink(picture, 100) is None  # still doesn't fit
    monkeypatch.setattr("porciya_bot.images.MAX_PIXELS", 1000)
    assert shrink(picture, 10**6) is None
