from __future__ import annotations

import base64
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from porciya_bot import i18n
from porciya_bot.analyzer import Analyzer, Prompts
from porciya_bot.db import repo
from porciya_bot.db.models import Activity, DailySummary, Joke, Meal, utcnow
from porciya_bot.llm import LLMClient, ModelRouter
from porciya_bot.meal_buffer import BufferedMeal, PhotoItem
from porciya_bot.pipeline import MealPipeline, strip_html
from porciya_bot.ratelimit import Quota

from .conftest import ROOT
from .fakes_anthropic import (
    FakeClient,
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

HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"


def make_pipeline(fake_bot, db, settings, responses, limit: int = 20):
    client = FakeClient(responses)
    llm = LLMClient(client, ModelRouter(settings))  # type: ignore[arg-type]
    analyzer = Analyzer(llm, Prompts.load(ROOT / "prompts"))
    return MealPipeline(fake_bot, db, analyzer, settings, Quota(db, per_hour=limit)), client  # type: ignore[arg-type]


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


def models(client) -> list[str]:
    return [c["model"] for c in client.messages.calls]


def last_prompt(client, i: int = -1) -> str:
    return client.messages.calls[i]["messages"][0]["content"][-1]["text"]


async def count(db, model) -> int:
    async with db.session() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def test_food_photo_only_is_estimated_by_sonnet(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("food_photo")), text_response(review_json())],
    )
    await p.process(meal(10))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
        jokes = list((await s.execute(select(Joke.text))).scalars())
    assert models(client) == [HAIKU, SONNET]  # classify, review; no extraction
    assert (row.kcal, row.macros_source, row.is_junk) == (850, "estimate", True)
    assert row.estimated_kcal == 850
    assert row.reply_message_id == fake_bot.sent[0]["message_id"]
    assert jokes == ["фея похудея"]
    # Claude's text, then the macro lines the bot appends.
    assert fake_bot.sent[0]["text"] == (
        "О, фея похудея прилетіла 🧚\n\n"
        "Білки: <b>35 г</b>\nЖири: <b>45 г</b>\nВуглеводи: <b>70 г</b>"
    )
    assert fake_bot.sent[0]["reply_parameters"].message_id == 10


async def test_photo_and_screenshot_store_logged_numbers(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot", "food_photo")),
            text_response(extract_json(kcal=620)),
            text_response(
                review_json(
                    kcal=999,
                    estimated_kcal=900,
                    macros_from="screenshot",
                    portion_vs_logged="underlogged",
                    screenshot_matches_photo="match",
                )
            ),
        ],
    )
    await p.process(meal(10, 11))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert models(client) == [HAIKU, HAIKU, SONNET]
    # The screenshot is the source of truth even if the reviewer returned other numbers.
    assert (row.kcal, row.protein_g, row.macros_source) == (620, 40, "screenshot")
    assert row.estimated_kcal == 900
    assert row.source_message_ids == "10,11"
    review_content = client.messages.calls[2]["messages"][0]["content"]
    # The reviewer sees the screenshot too, to check it matches the plate.
    assert sum(b["type"] == "image" for b in review_content) == 2
    assert '"logged_macros_from_screenshot"' in last_prompt(client)
    # The macro lines carry the screenshot's numbers, not the reviewer's.
    assert fake_bot.sent[0]["text"].endswith(
        "Білки: <b>40 г</b>\nЖири: <b>20 г</b>\nВуглеводи: <b>70 г</b>"
    )


TEXT_LOG = "Каша пшенична на воді\n132.5x 1 г 140 ккал\nБуряк варений\n194х 1 г 65 ккал"


async def test_app_log_pasted_as_text_is_trusted(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo")),
            text_response(
                review_json(kcal=205, estimated_kcal=0, macros_from="text_log", logged_weight_g=327)
            ),
        ],
    )
    m = meal(10)
    m.items = [PhotoItem("f10", 10, caption=TEXT_LOG)]
    await p.process(m)
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert "140 ккал" in last_prompt(client)
    assert (row.kcal, row.macros_source, row.estimated_kcal) == (205, "text_log", None)
    assert "327" in fake_bot.sent[0]["text"]


async def test_text_log_source_needs_a_caption(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo")),
            text_response(review_json(macros_from="text_log")),
        ],
    )
    await p.process(meal(10))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert row.macros_source == "estimate"


async def test_screenshot_mislabelled_next_to_a_food_photo_is_kept(
    db, settings, fake_bot, caplog
) -> None:
    # Haiku labelled the meal's app screenshot "day_screenshot": it used to be dropped,
    # and the reviewer said there was no screenshot.
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("day_screenshot", "food_photo", "food_photo")),
            text_response(extract_json(kcal=959, macros_shown=False)),
            text_response(review_json(macros_from="screenshot", screenshot_matches_photo="match")),
        ],
    )
    with caplog.at_level("INFO", logger="porciya_bot.pipeline"):
        await p.process(meal(10, 11, 12))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert models(client) == [HAIKU, HAIKU, SONNET]  # classify, extract (meal), review
    assert "Scope: meal" in client.messages.calls[1]["messages"][0]["content"][-1]["text"]
    review_content = client.messages.calls[2]["messages"][0]["content"]
    assert sum(b["type"] == "image" for b in review_content) == 3
    assert (row.kcal, row.macros_source) == (959, "screenshot")
    processed = next(r for r in caplog.records if r.msg == "meal processed")
    assert processed.roles == ["meal_screenshot", "food_photo", "food_photo"]


async def test_other_image_next_to_a_food_photo_goes_to_the_reviewer(
    db, settings, fake_bot
) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo", "other")),
            text_response(extract_json(confidence=0.2)),
            text_response(extract_json(confidence=0.2)),
            text_response(review_json()),
        ],
    )
    await p.process(meal(10, 11))
    review_content = client.messages.calls[-1]["messages"][0]["content"]
    assert sum(b["type"] == "image" for b in review_content) == 2
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert row.macros_source == "estimate"  # unreadable, the reviewer kept the photo estimate


async def test_logged_weight_is_shown_above_the_macros(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot", "food_photo")),
            text_response(extract_json(kcal=688, weight_g=646)),
            text_response(review_json(macros_from="screenshot", screenshot_matches_photo="match")),
        ],
    )
    await p.process(meal(10, 11))
    assert fake_bot.sent[0]["text"].endswith(
        "Вага порції: <b>646 г</b>\nБілки: <b>40 г</b>\nЖири: <b>20 г</b>\nВуглеводи: <b>70 г</b>"
    )


async def test_weight_read_by_the_reviewer_is_shown(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot", "food_photo")),
            text_response(extract_json(confidence=0.2)),
            text_response(extract_json(confidence=0.2)),
            text_response(
                review_json(
                    macros_from="screenshot",
                    screenshot_matches_photo="match",
                    logged_weight_g=300,
                )
            ),
        ],
    )
    await p.process(meal(10, 11))
    assert "Вага порції: <b>300 г</b>\nБілки:" in fake_bot.sent[0]["text"]


async def test_no_weight_line_for_a_photo_estimate(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot", "food_photo")),
            text_response(extract_json(kcal=300, weight_g=250)),
            text_response(review_json(screenshot_matches_photo="mismatch")),
        ],
    )
    await p.process(meal(10, 11))
    assert "Вага" not in fake_bot.sent[0]["text"]


async def test_screenshot_of_other_food_stores_the_photo_estimate(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot", "food_photo")),
            text_response(extract_json(kcal=300)),  # buckwheat logged...
            text_response(
                review_json(  # ...cake on the plate
                    dish="Торт",
                    kcal=900,
                    protein_g=10,
                    fat_g=50,
                    carbs_g=100,
                    screenshot_matches_photo="mismatch",
                )
            ),
        ],
    )
    await p.process(meal(10, 11))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert (row.kcal, row.fat_g, row.macros_source) == (900, 50, "estimate")
    assert fake_bot.sent[0]["text"].endswith(
        "Білки: <b>10 г</b>\nЖири: <b>50 г</b>\nВуглеводи: <b>100 г</b>"
    )


async def test_unreadable_meal_screenshot_goes_to_the_reviewer(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo", "meal_screenshot")),
            text_response(extract_json(confidence=0.2)),
            text_response("garbage"),
            text_response(review_json(kcal=700, macros_from="screenshot")),
        ],
    )
    await p.process(meal(10, 11))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert models(client) == [HAIKU, HAIKU, SONNET, SONNET]
    assert (row.kcal, row.macros_source) == (700, "screenshot")
    review_content = client.messages.calls[3]["messages"][0]["content"]
    assert sum(b["type"] == "image" for b in review_content) == 2
    assert "logged_macros_from_screenshot" not in last_prompt(client)


async def test_screenshot_nobody_could_read_is_stored_as_estimate(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo", "meal_screenshot")),
            text_response(extract_json(confidence=0.2)),
            text_response(extract_json(confidence=0.3)),
            text_response(review_json(kcal=780, macros_from="photo")),
        ],
    )
    await p.process(meal(10, 11))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert (row.kcal, row.macros_source) == (780, "estimate")


async def test_revision_replaces_meal_and_edits_reply(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo")),
            text_response(review_json(kcal=900)),
            text_response(classify_json("food_photo", "meal_screenshot")),
            text_response(extract_json(kcal=650)),
            text_response(review_json(kcal=650)),
        ],
    )
    await p.process(meal(10))
    await p.process(meal(10, 12, revision=2))
    async with db.session() as s:
        rows = list((await s.execute(select(Meal))).scalars())
    assert len(rows) == 1 and rows[0].kcal == 650 and rows[0].source_message_ids == "10,12"
    assert len(fake_bot.sent) == 1 and len(fake_bot.edited) == 1
    # The replaced meal is excluded from the "today so far" total given to Claude, and
    # isn't offered as a "previous meal" either.
    assert '"kcal": 0' in last_prompt(client)
    assert '"previous_meal"' not in last_prompt(client)


async def test_same_meal_resent_replaces_the_previous_one(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo")),
            text_response(review_json(kcal=900, dish="Обід")),
            text_response(classify_json("food_photo")),
            text_response(review_json(kcal=700, dish="Обід", same_meal_as_previous=True)),
        ],
    )
    await p.process(meal(10))
    async with db.session() as s:
        first = (await s.execute(select(Meal))).scalar_one()
        first_eaten_at = first.eaten_at
    # A new message (new token): not a buffer revision.
    await p.process(meal(20, token="t2"))
    async with db.session() as s:
        rows = list((await s.execute(select(Meal))).scalars())
    assert len(rows) == 1 and rows[0].kcal == 700 and rows[0].source_message_ids == "20"
    # The corrected meal keeps the time of the original.
    assert rows[0].eaten_at == first_eaten_at
    prompt = last_prompt(client)
    assert '"previous_meal"' in prompt and '"dish": "Обід"' in prompt
    # A new reply to the new photo, the old review is left alone.
    assert len(fake_bot.sent) == 2 and not fake_bot.edited


async def test_different_meal_keeps_the_previous_one(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo")),
            text_response(review_json(kcal=900)),
            text_response(classify_json("food_photo")),
            text_response(review_json(kcal=300, same_meal_as_previous=False)),
        ],
    )
    await p.process(meal(10))
    await p.process(meal(20, token="t2"))
    assert await count(db, Meal) == 2


async def test_old_meal_is_not_offered_as_previous(db, settings, fake_bot) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await add_meal(s, 7, utcnow() - timedelta(minutes=settings.resend_window_minutes + 5))
        await s.commit()
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo")),
            # Even if the reviewer claims so, there is nothing to replace.
            text_response(review_json(same_meal_as_previous=True)),
        ],
    )
    await p.process(meal(10))
    assert '"previous_meal"' not in last_prompt(client)
    assert await count(db, Meal) == 2


async def test_daily_summary_before_cutoff_goes_to_previous_day(
    db, settings, fake_bot, monkeypatch
) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("day_screenshot")),
            text_response(extract_json(kcal=2100, burned_kcal=350)),
            text_response(day_json()),
        ],
    )
    # 01:30 local on Dec 3 (00:30 UTC) -> counts for Dec 2
    monkeypatch.setattr("porciya_bot.pipeline.utcnow", lambda: datetime(2026, 12, 3, 0, 30))
    await p.process(meal(20))
    async with db.session() as s:
        row = (await s.execute(select(DailySummary))).scalar_one()
    assert (row.date, row.kcal, row.burned_kcal) == (date(2026, 12, 2), 2100, 350)
    assert await count(db, Meal) == 0
    assert models(client) == [HAIKU, HAIKU, SONNET]
    assert '"daily_summary_date": "2026-12-02"' in last_prompt(client)
    assert fake_bot.sent[0]["text"] == (
        "День так собі, 4/10\n\nБілки: <b>40 г</b>\nЖири: <b>20 г</b>\nВуглеводи: <b>70 г</b>"
    )


async def test_unreadable_day_screenshot_is_not_stored(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("day_screenshot")),
            text_response("bad"),
            text_response("bad"),
        ],
    )
    await p.process(meal(20))
    assert await count(db, DailySummary) == 0
    assert models(client) == [HAIKU, HAIKU, SONNET]
    assert "🔍" in fake_bot.sent[0]["text"]


async def test_not_food_gets_short_sonnet_reply(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("other")), text_response("Кіт не їжа 🐈")],
    )
    await p.process(meal(30))
    assert await count(db, Meal) == 0 and await count(db, DailySummary) == 0
    assert models(client) == [HAIKU, SONNET]
    assert '"situation": "shared_picture"' in last_prompt(client)
    assert fake_bot.sent[0]["text"] == "Кіт не їжа 🐈"


async def test_screenshot_without_photo_is_stored_and_reviewed(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot")),
            text_response(extract_json(kcal=540)),
            text_response(
                review_json(
                    kcal=999,
                    items=[],
                    estimated_kcal=0,
                    macros_from="screenshot",
                    screenshot_matches_photo="no_photo",
                )
            ),
        ],
    )
    await p.process(meal(31))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert models(client) == [HAIKU, HAIKU, SONNET]
    assert (row.kcal, row.macros_source, row.estimated_kcal) == (540, "screenshot", None)
    review_content = client.messages.calls[2]["messages"][0]["content"]
    assert sum(b["type"] == "image" for b in review_content) == 1
    assert any("No photo of the dish" in b.get("text", "") for b in review_content)


async def test_kcal_only_screenshot_keeps_kcal_and_estimates_macros(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot")),
            text_response(
                extract_json(kcal=838, protein_g=0, fat_g=0, carbs_g=0, macros_shown=False)
            ),
            text_response(
                review_json(
                    kcal=900,
                    items=[],
                    estimated_kcal=0,
                    macros_from="screenshot",
                    screenshot_matches_photo="no_photo",
                )
            ),
        ],
    )
    await p.process(meal(32))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert models(client) == [HAIKU, HAIKU, SONNET]  # no Sonnet extraction retry
    # kcal from the screenshot, macros from the reviewer's estimate.
    assert (row.kcal, row.protein_g, row.fat_g, row.carbs_g) == (838, 35, 45, 70)
    assert row.macros_source == "screenshot"
    prompt = last_prompt(client)
    assert '"logged_macros_from_screenshot": {\n  "kcal": 838\n }' in prompt


async def test_day_screenshot_without_macros_is_not_stored(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("day_screenshot")),
            text_response(extract_json(kcal=1900, macros_shown=False)),
        ],
    )
    await p.process(meal(33))
    assert await count(db, DailySummary) == 0
    assert "Не можу нормально прочитати" in fake_bot.sent[0]["text"]


def _b64(raw: bytes) -> str:
    return base64.standard_b64encode(raw).decode("ascii")


async def test_restaurant_menu_goes_between_screenshot_and_photo(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo", "menu_photo")),
            text_response(review_json(kcal=780, macros_from="menu")),
        ],
    )
    await p.process(meal(33, 34))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert models(client) == [HAIKU, SONNET]  # no extraction for a menu
    assert (row.kcal, row.macros_source) == (780, "menu")
    content = client.messages.calls[1]["messages"][0]["content"]
    kinds = [b["type"] for b in content]
    assert kinds == ["text", "image", "text", "image", "text"]
    assert "Restaurant menu" in content[0]["text"]
    assert content[1]["source"]["data"] == _b64(b"\xff\xd8fake-jpeg-f34")  # the menu
    assert content[3]["source"]["data"] == _b64(b"\xff\xd8fake-jpeg-f33")  # the dish


async def test_screenshot_beats_menu_numbers(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo", "menu_photo", "meal_screenshot")),
            text_response(extract_json(kcal=610)),
            text_response(review_json(kcal=610, macros_from="screenshot")),
        ],
    )
    await p.process(meal(35, 36, 37))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert (row.kcal, row.macros_source) == (610, "screenshot")
    texts = [b["text"] for b in client.messages.calls[2]["messages"][0]["content"] if "text" in b]
    assert texts[0].startswith("Calorie-app screenshot") and "Restaurant menu" in texts[1]


async def test_menu_alone_gets_a_short_reply(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("menu_photo")), text_response("Бери салат з тунцем 🥗")],
    )
    await p.process(meal(38))
    assert await count(db, Meal) == 0
    assert models(client) == [HAIKU, SONNET]
    assert '"situation": "menu_only"' in last_prompt(client)


async def test_unreadable_screenshot_without_photo_is_not_stored(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("meal_screenshot")),
            text_response(extract_json(confidence=0.2)),
            text_response(extract_json(confidence=0.3)),
        ],
    )
    await p.process(meal(32))
    assert await count(db, Meal) == 0
    assert models(client) == [HAIKU, HAIKU, SONNET]  # no review call
    assert "Не можу нормально прочитати" in fake_bot.sent[0]["text"]


async def test_activity_screenshot_is_stored_and_counted(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("activity_screenshot")),
            text_response(activity_extract_json(kcal_burned=420)),
            text_response(activity_json()),
            # A meal later that day sees the burned calories in its context.
            text_response(classify_json("food_photo")),
            text_response(review_json()),
        ],
    )
    await p.process(meal(40, token="gym"))
    async with db.session() as s:
        row = (await s.execute(select(Activity))).scalar_one()
    assert (row.kcal_burned, row.minutes, row.description) == (420, 60, "силове тренування")
    assert row.reply_message_id == fake_bot.sent[0]["message_id"]
    assert models(client) == [HAIKU, HAIKU, SONNET]
    assert '"activity_from_screenshot"' in last_prompt(client)
    assert (
        fake_bot.sent[0]["text"] == "Залізо тягав, а не телефон 💪\n\n🔥 Спалено: <b>420 ккал</b>"
    )
    assert await count(db, Meal) == 0

    await p.process(meal(41, token="lunch"))
    assert '"burned_kcal": 420' in last_prompt(client)
    assert '"workouts_logged": 1' in last_prompt(client)


async def test_unreadable_activity_screenshot_is_not_stored(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("activity_screenshot")),
            text_response(activity_extract_json(confidence=0.1)),
            text_response(activity_extract_json(confidence=0.2)),
        ],
    )
    await p.process(meal(42))
    assert await count(db, Activity) == 0
    assert "Не можу нормально прочитати" in fake_bot.sent[0]["text"]


async def test_revision_from_workout_to_meal_replaces_the_workout(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("activity_screenshot")),
            text_response(activity_extract_json()),
            text_response(activity_json()),
            text_response(classify_json("food_photo", "activity_screenshot")),
            text_response(review_json()),
        ],
    )
    await p.process(meal(43))
    await p.process(meal(43, 44, revision=2))
    assert await count(db, Activity) == 0
    assert await count(db, Meal) == 1
    assert len(fake_bot.edited) == 1


async def test_unusable_classification_sends_everything_to_review(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response("???"), text_response(review_json())],
    )
    await p.process(meal(32, 33))
    assert models(client) == [HAIKU, SONNET]
    review_content = client.messages.calls[1]["messages"][0]["content"]
    assert sum(b["type"] == "image" for b in review_content) == 2
    assert await count(db, Meal) == 1


async def test_profile_is_sent_to_the_reviewer(db, settings, fake_bot) -> None:
    async with db.session() as s:
        user = await add_user(s, 7)
        user.age, user.activity = 32, "3 тренування на тиждень"
        await repo.add_weight(s, 7, 102.0)
        await s.commit()
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("food_photo")), text_response(review_json())],
    )
    await p.process(meal(10))
    prompt = last_prompt(client)
    assert '"age": 32' in prompt and "3 тренування" in prompt and '"weight_kg": 102.0' in prompt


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
        [
            text_response(classify_json("food_photo")),
            text_response("nope"),
            text_response("nope"),
            text_response("Просто смачно 😋"),
        ],
    )
    await p.process(meal(50))
    assert await count(db, Meal) == 0
    assert fake_bot.sent[0]["text"] == "Просто смачно 😋"


async def test_rate_limit(db, settings, fake_bot) -> None:
    p, client = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("food_photo")), text_response(review_json())],
        limit=1,
    )
    await p.process(meal(60, token="a"))
    await p.process(meal(61, token="b"))
    assert len(client.messages.calls) == 2
    assert "⏳" in fake_bot.sent[-1]["text"]


async def test_unsupported_image_type(db, settings, fake_bot) -> None:
    p, client = make_pipeline(fake_bot, db, settings, [])
    await p.process(meal(70, media_type="image/heic"))
    assert client.messages.calls == []
    assert "🖼" in fake_bot.sent[0]["text"]


def test_strip_html() -> None:
    assert strip_html("<b>a</b> &amp; <i>b</i>") == "a & b"
