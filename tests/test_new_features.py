"""Text meals, corrections, /undo lookups, the week, targets, weight trend, restore check."""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from porciya_bot.analyzer import Analyzer, Prompts
from porciya_bot.backup import backup, verify_restore
from porciya_bot.chat import ChatResponder
from porciya_bot.clock import DayClock
from porciya_bot.db import repo, stats
from porciya_bot.db.models import Activity, Meal, User, WeightEntry
from porciya_bot.formatting import format_profile, format_today, format_week, format_weight
from porciya_bot.llm import LLMClient, ModelRouter
from porciya_bot.meal_buffer import BufferedMeal, PhotoItem
from porciya_bot.migrate import upgrade_to_head
from porciya_bot.pipeline import MAX_IMAGE_BYTES, MealPipeline
from porciya_bot.profile import (
    DEFAULT_ACTIVITY_FACTOR,
    profile_payload,
    protein_target_g,
    snap_factor,
    targets,
    weight_change,
    weight_trend,
)
from porciya_bot.profile_factors import backfill_factors, refresh_factors
from porciya_bot.ratelimit import Quota

from .conftest import ROOT
from .fakes_anthropic import FakeClient, api_error, review_json, text_response
from .helpers import add_meal, add_user
from .test_chat import BOT, ME, msg

CLOCK = DayClock(ZoneInfo("Europe/Warsaw"))


def make(fake_bot, db, settings, responses):
    client = FakeClient(responses)
    analyzer = Analyzer(LLMClient(client, ModelRouter(settings)), Prompts.load(ROOT / "prompts"))  # type: ignore[arg-type]
    pipeline = MealPipeline(fake_bot, db, analyzer, settings, Quota(db, per_hour=20))  # type: ignore[arg-type]
    return pipeline, analyzer, client


def text_meal(text: str = "два яйця і тост з маслом", mid: int = 77) -> BufferedMeal:
    return BufferedMeal.from_text(
        chat_id=-100, user_id=7, first_name="Оля", username=None, text=text, message_id=mid
    )


def user(**kw) -> User:
    base = {"id": 1, "chat_id": -100, "age": 30, "height_cm": 180, "sex": "male"}
    return User(**(base | kw))


# --- text meals ------------------------------------------------------------------------


async def test_text_meal_goes_straight_to_review_and_is_stored(db, settings, fake_bot) -> None:
    p, _, client = make(
        fake_bot,
        db,
        settings,
        [text_response(review_json(dish="Яйця з тостом", kcal=420, estimated_kcal=420))],
    )
    await p.process(text_meal())
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    # No classification, no images: a single review call.
    assert len(client.messages.calls) == 1
    content = client.messages.calls[0]["messages"][0]["content"]
    assert not any(b["type"] == "image" for b in content)
    assert "No images at all" in content[0]["text"]
    assert "два яйця і тост з маслом" in content[-1]["text"]
    assert (row.dish, row.kcal, row.macros_source) == ("Яйця з тостом", 420, "text")
    assert row.source_message_ids == "77" and row.message_id == 77
    assert fake_bot.sent[0]["reply_parameters"].message_id == 77


def test_buffered_meal_caption_includes_text() -> None:
    m = text_meal("суп")
    assert (m.caption, m.first_message_id, m.message_ids) == ("суп", 77, [77])


# --- images we can't read ----------------------------------------------------------------


async def test_too_large_image_gets_its_own_message(db, settings, fake_bot) -> None:
    class BigBot(type(fake_bot)):
        async def download(self, file_id, *a, **kw):
            return io.BytesIO(b"x" * (MAX_IMAGE_BYTES + 1))

    bot = BigBot()
    p, _, client = make(bot, db, settings, [])
    meal = BufferedMeal(
        chat_id=-100,
        user_id=7,
        first_name="Оля",
        username=None,
        items=[PhotoItem("f1", 1, "image/png")],
        first_at=0,
    )
    await p.process(meal)
    assert client.messages.calls == []
    assert "5 МБ" in bot.sent[0]["text"]


async def test_heic_message_says_send_as_photo(db, settings, fake_bot) -> None:
    p, _, _ = make(fake_bot, db, settings, [])
    meal = BufferedMeal(
        chat_id=-100,
        user_id=7,
        first_name="Оля",
        username=None,
        items=[PhotoItem("f1", 1, "image/heic")],
        first_at=0,
    )
    await p.process(meal)
    assert "HEIC" in fake_bot.sent[0]["text"]


# --- per-user language ---------------------------------------------------------------------


async def test_review_uses_the_users_language(db, settings, fake_bot) -> None:
    async with db.session() as s:
        u = await add_user(s, 7, name="Оля")
        u.language = "en"
        await s.commit()
    p, _, client = make(fake_bot, db, settings, [text_response(review_json())])
    await p.process(text_meal())
    assert "Reply language: English." in client.messages.calls[0]["system"][0]["text"]
    assert "Protein: <b>35 g</b>" in fake_bot.sent[0]["text"]


# --- corrections by replying to a review ----------------------------------------------


def correction(**kw) -> str:
    data = {
        "is_correction": True,
        "dish": "Пів бургера",
        "kcal": 425,
        "protein_g": 18,
        "fat_g": 22,
        "carbs_g": 35,
        "health_score": 3,
        "reply_text": "Ок, половина — 425 ккал.",
    }
    return json.dumps(data | kw, ensure_ascii=False)


async def _meal_with_review(db, uid: int = 7, reply_id: int = 10) -> int:
    async with db.session() as s:
        await add_user(s, uid)
        m = await add_meal(s, uid, datetime(2026, 12, 3, 11, 0), 850, message_id=5)
        m.reply_message_id = reply_id
        await s.commit()
        return m.id


def responder(fake_bot, db, settings, responses):
    p, analyzer, client = make(fake_bot, db, settings, responses)
    r = ChatResponder(fake_bot, db, analyzer, settings, Quota(db, per_hour=20), p, ME)  # type: ignore[arg-type]
    return r, client


async def test_reply_with_facts_corrects_the_meal(db, settings, fake_bot) -> None:
    meal_id = await _meal_with_review(db)
    r, client = responder(fake_bot, db, settings, [text_response(correction())])
    review = msg("Бургер, 3/10", user=BOT, mid=10)
    await r.respond(msg("це була половина", reply_to=review))
    call = client.messages.calls[0]
    assert call["model"] == "claude-sonnet-5-5"
    assert '"kcal": 850' in call["messages"][0]["content"][0]["text"]
    async with db.session() as s:
        row = await s.get(Meal, meal_id)
    assert (row.kcal, row.protein_g, row.dish, row.macros_source) == (
        425,
        18,
        "Пів бургера",
        "corrected",
    )
    text = fake_bot.sent[0]["text"]
    assert text.startswith("Ок, половина") and "Було 850 → тепер <b>425 ккал</b>" in text


async def test_reply_without_facts_changes_nothing(db, settings, fake_bot) -> None:
    meal_id = await _meal_with_review(db)
    r, _ = responder(
        fake_bot,
        db,
        settings,
        [text_response(correction(is_correction=False, reply_text="Бургер є бургер."))],
    )
    await r.respond(msg("та нормальна тарілка", reply_to=msg("3/10", user=BOT, mid=10)))
    async with db.session() as s:
        assert (await s.get(Meal, meal_id)).kcal == 850
    assert fake_bot.sent[0]["text"] == "Бургер є бургер."


async def test_someone_elses_meal_is_just_chat(db, settings, fake_bot) -> None:
    meal_id = await _meal_with_review(db, uid=8)  # Petro's meal
    r, client = responder(fake_bot, db, settings, [text_response("Це не твій бургер 😏")])
    await r.respond(msg("там половина", reply_to=msg("3/10", user=BOT, mid=10)))
    assert client.messages.calls[0]["model"] == "claude-sonnet-5-5"  # plain chat reply
    async with db.session() as s:
        assert (await s.get(Meal, meal_id)).kcal == 850


async def test_correction_api_error(db, settings, fake_bot) -> None:
    await _meal_with_review(db)
    r, _ = responder(fake_bot, db, settings, [api_error()])
    await r.respond(msg("половина", reply_to=msg("3/10", user=BOT, mid=10)))
    assert "недоступний" in fake_bot.sent[0]["text"]


# --- /undo lookups -----------------------------------------------------------------------


async def test_entry_for_message_finds_by_reply_or_source(db) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        m = await add_meal(s, 7, datetime(2026, 12, 3, 11, 0), message_id=5)
        m.source_message_ids, m.reply_message_id = "5,15,25", 99
        a = await repo.add_activity(
            s,
            Activity(
                user_id=7,
                chat_id=-100,
                message_id=40,
                source_message_ids="40",
                reply_message_id=41,
                done_at=datetime(2026, 12, 3, 12, 0),
                description="біг",
                minutes=30,
                kcal_burned=300,
            ),
        )
        await s.commit()
        for mid in (5, 15, 25, 99):
            assert (await repo.entry_for_message(s, -100, mid)).id == m.id
        assert await repo.entry_for_message(s, -100, 2) is None  # "2" is inside "25"
        assert await repo.entry_for_message(s, -200, 5) is None  # other chat
        assert (await repo.entry_for_message(s, -100, 41)).id == a.id


async def test_latest_entry_prefers_the_newer_of_meal_and_workout(db) -> None:
    async with db.session() as s:
        await add_user(s, 7)
        await add_meal(s, 7, datetime(2026, 12, 3, 11, 0))
        since = datetime(2026, 12, 3, 0, 0)
        assert isinstance(await repo.latest_entry(s, 7, -100, since), Meal)
        await repo.add_activity(
            s,
            Activity(
                user_id=7,
                chat_id=-100,
                message_id=40,
                done_at=datetime(2026, 12, 3, 12, 0),
                description="біг",
                minutes=30,
                kcal_burned=300,
            ),
        )
        assert isinstance(await repo.latest_entry(s, 7, -100, since), Activity)
        assert await repo.latest_entry(s, 7, -100, datetime(2026, 12, 4)) is None
        assert await repo.latest_entry(s, 8, -100, since) is None


# --- targets -------------------------------------------------------------------------------


def test_targets_use_factor_goal_and_workouts() -> None:
    u = user(activity_factor_work=1.2, activity_factor_total=1.55, goal="lose")
    # BMR = 10*90 + 6.25*180 - 5*30 + 5 = 1880
    t = targets(u, 90.0)
    assert t is not None
    # Maintenance 1880 × 1.55 = 2914, a 20% cut = 583.
    assert (t.maintenance_kcal, t.goal_adjust_kcal, t.kcal, t.goal) == (2914, -583, 2331, "lose")
    assert t.source == "formula"
    # A day with a logged workout: the work-only factor (2256 − 451), plus half the burned.
    t2 = targets(u, 90.0, burned_today=400)
    assert t2 is not None
    assert (t2.base_kcal, t2.burned_kcal, t2.burned_counted_kcal, t2.kcal) == (1805, 400, 200, 2005)
    full = targets(u, 90.0, burned_today=400, eatback=1.0)
    assert full is not None and full.kcal == 2205


def test_targets_defaults_and_floor() -> None:
    assert targets(user(age=None), 90.0) is None
    t = targets(user(), 90.0)
    assert (
        t is not None and t.kcal == round(1880 * DEFAULT_ACTIVITY_FACTOR) and t.goal == "maintain"
    )
    tiny = targets(user(sex="female", height_cm=150, age=80, goal="lose"), 40.0)
    assert tiny is not None and tiny.kcal == 1200


def test_protein_target_caps_on_bmi() -> None:
    # Maintenance without training: 1.4 g/kg.
    assert protein_target_g(user(), 70.0) == 98
    # 180 cm at BMI 27 ≈ 87.5 kg → 122 g, not 1.4 × 130.
    assert protein_target_g(user(), 130.0) == 122
    assert protein_target_g(user(height_cm=None), 130.0) == 182
    assert protein_target_g(user(), None) is None


def test_snap_factor() -> None:
    assert (snap_factor(1.4), snap_factor(2.5), snap_factor(0), snap_factor(None)) == (
        1.375,
        1.9,
        None,
        None,
    )


def test_payload_carries_targets() -> None:
    entries = [WeightEntry(kg=90.0, recorded_at=datetime(2026, 12, 1))]
    payload = profile_payload(user(goal="gain"), entries)
    # 2256 + 10% = 226 kcal surplus.
    assert payload["daily_kcal_target_today"] == 2256 + 226
    assert payload["daily_kcal_target_goal"] == "gain"
    # Gaining: 1.8 g/kg on 87.5 kg (BMI 27 at 180 cm), range 1.6–2.2.
    assert payload["daily_protein_target_g"] == 157
    assert payload["daily_protein_range_g"] == [140, 192]
    assert payload["daily_fiber_target_g"] == 35
    assert (payload["min_kcal"], payload["reference_weight_kg"]) == (1500, 87.5)
    assert payload["maintenance_source"] == "formula"
    assert "observed_maintenance_kcal" not in payload


def test_today_shows_target_left_or_over() -> None:
    t = targets(user(), 90.0)
    assert t is not None
    totals = stats.DayTotals(kcal=1000, protein_g=60, meals=2, source="meals")
    text = format_today("Оля", totals, "uk", t)
    assert f"лишилось <b>{t.kcal - 1000}</b>" in text and "Білок: 60 з 122 г" in text
    assert "Клітковина: 0 з 32 г" in text
    over = stats.DayTotals(kcal=t.kcal + 300, meals=5, source="meals")
    assert "перебір <b>300</b>" in format_today("Оля", over, "uk", t)
    assert "/height" in format_today("Оля", totals, "uk", None)


# --- profile factors ---------------------------------------------------------------------


async def test_refresh_factors_reads_and_snaps(settings) -> None:
    client = FakeClient(
        [
            text_response(
                json.dumps(
                    {"activity_factor_work": 1.3, "activity_factor_total": 1.2, "goal": "lose"}
                )
            )
        ]
    )
    analyzer = Analyzer(LLMClient(client, ModelRouter(settings)), Prompts.load(ROOT / "prompts"))  # type: ignore[arg-type]
    u = user(activity="офіс, зал 3 рази", about="хочу схуднути")
    await refresh_factors(u, analyzer)
    assert (u.activity_factor_work, u.activity_factor_total, u.goal) == (1.375, 1.375, "lose")
    assert client.messages.calls[0]["model"] == "claude-haiku-5-5"
    assert "офіс, зал 3 рази" in client.messages.calls[0]["messages"][0]["content"][0]["text"]
    # Both texts cleared → back to defaults, no API call.
    u.activity = u.about = None
    await refresh_factors(u, analyzer)
    assert (u.activity_factor_work, u.goal) == (None, None)
    assert len(client.messages.calls) == 1


async def test_refresh_factors_keeps_old_values_on_api_error(settings) -> None:
    client = FakeClient([api_error()])
    analyzer = Analyzer(LLMClient(client, ModelRouter(settings)), Prompts.load(ROOT / "prompts"))  # type: ignore[arg-type]
    u = user(activity="офіс", activity_factor_work=1.2, activity_factor_total=1.375)
    await refresh_factors(u, analyzer)
    assert u.activity_factor_total == 1.375


async def test_backfill_only_users_with_texts_and_no_factors(db, settings) -> None:
    reply = json.dumps({"activity_factor_work": 1.2, "activity_factor_total": 1.55, "goal": "gain"})
    client = FakeClient([text_response(reply)])
    analyzer = Analyzer(LLMClient(client, ModelRouter(settings)), Prompts.load(ROOT / "prompts"))  # type: ignore[arg-type]
    async with db.session() as s:
        (await add_user(s, 1)).activity = "склад"
        await add_user(s, 2)  # nothing to read
        done = await add_user(s, 3)
        done.about, done.activity_factor_total, done.special_condition = "x", 1.2, "none"
        await s.commit()
    assert await backfill_factors(db, analyzer) == 1
    async with db.session() as s:
        assert (await s.get(User, 1)).goal == "gain"


# --- weight trend --------------------------------------------------------------------------


def w(kg: float, day: int) -> WeightEntry:
    return WeightEntry(kg=kg, recorded_at=datetime(2026, 12, day, 8, 0))


def test_weight_trend_averages_weeks() -> None:
    assert weight_trend([w(90, 1)]) is None
    single = weight_trend([w(91, 1), w(90, 2)])
    assert single is not None and (single.avg_kg, single.delta) == (90.5, None)
    # Two weigh-ins in the 30 days before (Oct 20, Nov 5), three in the last 30 days.
    entries = [
        WeightEntry(kg=92, recorded_at=datetime(2026, 10, 20, 8, 0)),
        WeightEntry(kg=91.6, recorded_at=datetime(2026, 11, 5, 8, 0)),
        w(90.4, 1),
        w(91.8, 11),
        w(90.2, 12),
    ]
    trend = weight_trend(entries)
    assert trend is not None
    assert (trend.avg_kg, trend.prev_avg_kg, trend.delta) == (90.8, 91.8, -1.0)
    # The whole month counts: weigh-ins three weeks apart are averaged together.
    month = weight_trend([w(91, 1), w(89, 22)])
    assert month is not None and month.avg_kg == 90.0
    change = weight_change(entries)
    assert change is not None
    text = format_weight(change, date(2026, 12, 11), "uk", weight_trend(entries))
    assert "Середня за місяць: <b>90.8 кг</b> (місяць тому 91.8 кг, −1 кг)" in text


def test_profile_card_shows_target_and_trend() -> None:
    entries = [w(91, 10), w(90, 12)]
    u = user(first_name="Оля")
    card = format_profile(u, entries, "uk", targets(u, 90.0), weight_trend(entries))
    assert "Середня за місяць: 90.5 кг" in card and "Норма: ≈" in card
    assert "Білок: 122 г на день (норма 105–140 г)" in card and "Клітковина: від 32 г" in card


# --- the week ------------------------------------------------------------------------------


async def test_week_stats_and_photo_gap(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        m = await add_meal(s, 1, datetime(2026, 12, 10, 12, 0), 500)
        m.macros_source, m.estimated_kcal = "screenshot", 650
        await add_meal(s, 1, datetime(2026, 12, 10, 18, 0), 1000)
        await add_meal(s, 1, datetime(2026, 12, 12, 12, 0), 1500)
        await add_meal(s, 1, datetime(2026, 12, 12, 18, 0), 500)
        await add_meal(s, 1, datetime(2026, 12, 1, 12, 0), 9999)  # outside the week
        await s.commit()
        week = await stats.week_stats(s, 1, date(2026, 12, 12), CLOCK)
    assert week.days[0][0] == date(2026, 12, 6)
    assert len(week.logged_days) == 2 and week.avg("kcal") == 1750
    assert (week.checked_meals, week.photo_gap_pct) == (1, 30)
    text = format_week("Оля", week, "uk", None, None)
    assert "Сб 12.12 — 2000 ккал" in text and "Пн 07.12 — —" in text
    assert "<b>1750 ккал</b>" in text and "<b>30%</b> більше" in text
    assert format_week("Оля", stats.WeekStats(days=[]), "uk").startswith("📭")


# --- backup restore check --------------------------------------------------------------


def test_verify_restore_migrates_a_scratch_copy(tmp_path) -> None:
    src = tmp_path / "live.db"
    upgrade_to_head(ROOT / "migrations", f"sqlite:///{src}")
    dest = backup(src, tmp_path / "backups", keep=3)
    before = dest.read_bytes()
    verify_restore(dest, ROOT / "migrations")
    assert dest.read_bytes() == before  # the backup itself is untouched


def test_verify_restore_fails_on_a_broken_backup(tmp_path) -> None:
    bad = tmp_path / "bad.db"
    conn = sqlite3.connect(bad)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version VALUES ('no_such_revision')")
    conn.commit()
    conn.close()
    with pytest.raises(Exception):  # noqa: B017 - alembic raises its own error types
        verify_restore(bad, ROOT / "migrations")
