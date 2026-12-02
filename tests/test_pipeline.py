from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import func, select

from porciya_bot import i18n
from porciya_bot.analyzer import Analyzer
from porciya_bot.db.models import DailySummary, Joke, Meal
from porciya_bot.meal_buffer import BufferedMeal, PhotoItem
from porciya_bot.pipeline import MealPipeline, strip_html
from porciya_bot.ratelimit import RateLimiter

from .fakes_anthropic import FakeClient, analysis_json, api_error, text_response


def make_pipeline(fake_bot, db, settings, responses, limit: int = 20):
    client = FakeClient(responses)
    analyzer = Analyzer(client, model="m", max_tokens=800, system_prompt="s")  # type: ignore[arg-type]
    return MealPipeline(fake_bot, db, analyzer, settings, RateLimiter(limit)), client  # type: ignore[arg-type]


def meal(*mids: int, token: str = "t1", revision: int = 1, media_type="image/jpeg") -> BufferedMeal:
    return BufferedMeal(
        chat_id=-100,
        user_id=7,
        first_name="Оля",
        username="olya",
        items=[PhotoItem(f"f{m}", m, media_type) for m in mids],
        first_at=0,
        token=token,
        revision=revision,
    )


async def count(db, model) -> int:
    async with db.session() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def test_meal_is_stored_and_reviewed(db, settings, fake_bot) -> None:
    p, client = make_pipeline(fake_bot, db, settings, [text_response(analysis_json())])
    await p.process(meal(10, 11))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
        jokes = list((await s.execute(select(Joke.text))).scalars())
    assert (row.kcal, row.is_junk, row.source_message_ids) == (850, True, "10,11")
    assert row.reply_message_id == fake_bot.sent[0]["message_id"]
    assert jokes == ["фея похудея"]
    # The whole message is Claude's text: no bot-made footer is appended.
    assert fake_bot.sent[0]["text"] == "О, фея похудея прилетіла 🧚"
    assert fake_bot.sent[0]["reply_parameters"].message_id == 10
    assert len(client.messages.calls[0]["messages"][0]["content"]) == 3  # 2 images + text


async def test_revision_replaces_meal_and_edits_reply(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(analysis_json(kcal=900)),
            text_response(analysis_json(kcal=650, macros_source="screenshot")),
        ],
    )
    await p.process(meal(10))
    await p.process(meal(10, 12, revision=2))
    async with db.session() as s:
        rows = list((await s.execute(select(Meal))).scalars())
    assert len(rows) == 1 and rows[0].kcal == 650 and rows[0].source_message_ids == "10,12"
    assert len(fake_bot.sent) == 1 and len(fake_bot.edited) == 1
    # The replaced meal is excluded from the "today so far" total given to Claude.
    second_prompt = client.messages.calls[1]["messages"][0]["content"][-1]["text"]
    assert '"kcal": 0' in second_prompt


async def test_daily_summary_before_cutoff_goes_to_previous_day(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot, db, settings, [text_response(analysis_json(kind="daily_summary", kcal=2100))]
    )
    # 01:30 local on Dec 3 (00:30 UTC) -> counts for Dec 2
    await p.process(meal(20), eaten_at=datetime(2026, 12, 3, 0, 30))
    async with db.session() as s:
        row = (await s.execute(select(DailySummary))).scalar_one()
    assert (row.date, row.kcal) == (date(2026, 12, 2), 2100)
    assert await count(db, Meal) == 0
    prompt = client.messages.calls[0]["messages"][0]["content"][-1]["text"]
    assert '"daily_summary_date": "2026-12-02"' in prompt


async def test_unclear_is_not_stored(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(analysis_json(kind="unclear", reply_text="Де фото страви? 📸"))],
    )
    await p.process(meal(30))
    assert await count(db, Meal) == 0 and await count(db, DailySummary) == 0
    assert fake_bot.sent[0]["text"] == "Де фото страви? 📸"


async def test_api_failure_replies_with_apology(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(fake_bot, db, settings, [api_error(503)])
    await p.process(meal(40))
    assert await count(db, Meal) == 0
    assert len(fake_bot.sent) == 1
    assert fake_bot.sent[0]["text"] in i18n.variants("errors.api")


async def test_fallback_reply_is_not_stored(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response("nope"), text_response("nope"), text_response("Просто смачно 😋")],
    )
    await p.process(meal(50))
    assert await count(db, Meal) == 0
    assert fake_bot.sent[0]["text"] == "Просто смачно 😋"


async def test_rate_limit(db, settings, fake_bot) -> None:
    p, client = make_pipeline(fake_bot, db, settings, [text_response(analysis_json())], limit=1)
    await p.process(meal(60, token="a"))
    await p.process(meal(61, token="b"))
    assert len(client.messages.calls) == 1
    assert "⏳" in fake_bot.sent[-1]["text"]


async def test_unsupported_image_type(db, settings, fake_bot) -> None:
    p, client = make_pipeline(fake_bot, db, settings, [])
    await p.process(meal(70, media_type="image/heic"))
    assert client.messages.calls == []
    assert "🖼" in fake_bot.sent[0]["text"]


def test_strip_html() -> None:
    assert strip_html("<b>a</b> &amp; <i>b</i>") == "a & b"
