"""The nutrition logic: eat-back, goal adjustment, floors, age limit, alcohol and fibre,
meal types, complete days, observed maintenance, protein ranges, special conditions."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram.filters import CommandObject
from pydantic import ValidationError
from sqlalchemy import create_engine, select, text

from porciya_bot.analyzer import (
    CORRECT_SCHEMA,
    EXTRACT_SCHEMA,
    PROFILE_SCHEMA,
    REVIEW_SCHEMA,
    Analyzer,
    MealCorrection,
    Prompts,
)
from porciya_bot.clock import DayClock
from porciya_bot.db import repo, stats
from porciya_bot.db.models import DailySummary, Meal, User, WeightEntry
from porciya_bot.formatting import format_profile, format_today, format_week
from porciya_bot.handlers.commands import build_router
from porciya_bot.llm import LLMClient, ModelRouter
from porciya_bot.maintenance import estimated_maintenance, observed_maintenance
from porciya_bot.migrate import upgrade_to_head
from porciya_bot.profile import (
    ProteinRange,
    age_too_young,
    bmr_kcal,
    fiber_target_g,
    goal_adjust_kcal,
    parse_age,
    profile_payload,
    protein_range,
    reference_weight,
    targets,
)
from porciya_bot.profile_factors import backfill_factors, refresh_factors

from .conftest import ROOT, make_settings
from .fakes_anthropic import FakeClient, classify_json, extract_json, review_json, text_response
from .helpers import add_meal, add_user
from .test_pipeline import make_pipeline, meal

CLOCK = DayClock(ZoneInfo("Europe/Warsaw"))


def user(**kw) -> User:
    base = {"id": 1, "chat_id": -100, "age": 30, "height_cm": 180, "sex": "male"}
    return User(**(base | kw))


# --- 1. eat-back -----------------------------------------------------------------------------


def test_only_part_of_workout_kcal_goes_into_the_budget() -> None:
    u = user(activity_factor_work=1.2, activity_factor_total=1.55)
    rest = targets(u, 90.0)
    half = targets(u, 90.0, burned_today=600)
    none = targets(u, 90.0, burned_today=600, eatback=0)
    assert rest is not None and half is not None and none is not None
    # A workout day uses the work-only factor (1880 × 1.2) and adds half the burned kcal.
    assert (half.base_kcal, half.burned_kcal, half.burned_counted_kcal) == (2256, 600, 300)
    assert half.kcal == 2556 and none.kcal == 2256
    assert rest.kcal == round(1880 * 1.55) and rest.burned_counted_kcal == 0


def test_today_explains_the_counted_share() -> None:
    t = targets(user(), 90.0, burned_today=600)
    totals = stats.DayTotals(kcal=1500, meals=3, source="meals", burned_kcal=600, activities=1)
    text = format_today("Оля", totals, "uk", t)
    assert "Спалено 600 ккал · у бюджет зараховано 300" in text
    assert "counted" not in text


def test_summary_burned_kcal_also_uses_the_work_factor() -> None:
    summary = DailySummary(
        user_id=1, date=date(2026, 12, 2), kcal=2000, protein_g=1, fat_g=1, carbs_g=1
    )
    summary.burned_kcal, summary.fiber_g = 500, 0
    day = stats.DayTotals()
    day.apply_summary(summary)
    u = user(activity_factor_work=1.375, activity_factor_total=1.725)
    t = targets(u, 90.0, day.burned_kcal)
    assert t is not None and t.maintenance_kcal == round(1880 * 1.375)
    assert t.kcal == t.base_kcal + 250


def test_eatback_setting(tmp_path) -> None:
    assert make_settings(tmp_path).workout_eatback == 0.5
    assert make_settings(tmp_path, workout_eatback=0.3).workout_eatback == 0.3
    with pytest.raises(ValidationError):
        make_settings(tmp_path, workout_eatback=1.5)


# --- 2. goal adjustment relative to maintenance --------------------------------------------


def test_cut_for_a_55kg_sedentary_woman() -> None:
    u = user(sex="female", height_cm=165, goal="lose")
    t = targets(u, 55.0)
    # BMR 1270 × 1.2 = 1524; 20% = 305 (the 1%/week cap is 605).
    assert t is not None and (t.maintenance_kcal, t.goal_adjust_kcal) == (1524, -305)
    assert t.kcal == 1219


def test_cut_for_an_80kg_average_man() -> None:
    u = user(activity_factor_work=1.375, activity_factor_total=1.55, goal="lose")
    t = targets(u, 80.0)
    # BMR 1780 × 1.55 = 2759; 20% = 552.
    assert t is not None and (t.maintenance_kcal, t.goal_adjust_kcal, t.kcal) == (2759, -552, 2207)


def test_cut_for_a_130kg_man() -> None:
    u = user(age=35, height_cm=185, goal="lose")
    t = targets(u, 130.0)
    # BMR 2286 × 1.2 = 2743; 20% = 549, well under the 1430 weekly and 1000 daily caps.
    assert t is not None and (t.maintenance_kcal, t.goal_adjust_kcal, t.kcal) == (2743, -549, 2194)


def test_cut_caps() -> None:
    # 1% of 40 kg a week = 440 kcal a day, less than 20% of 3000.
    assert goal_adjust_kcal("lose", 3000, 40) == -440
    # Never more than 1000 kcal a day.
    assert goal_adjust_kcal("lose", 6000, 200) == -1000
    assert goal_adjust_kcal("maintain", 3000, 90) == 0


def test_surplus_for_someone_bulking() -> None:
    u = user(
        age=25, height_cm=175, activity_factor_work=1.2, activity_factor_total=1.55, goal="gain"
    )
    t = targets(u, 70.0)
    # BMR 1674 × 1.55 = 2595; +10% = 260.
    assert t is not None and (t.maintenance_kcal, t.goal_adjust_kcal, t.kcal) == (2595, 260, 2855)
    # Clamped to 150–500.
    assert goal_adjust_kcal("gain", 1150, 45) == 150
    assert goal_adjust_kcal("gain", 6000, 120) == 500


# --- 3. floor by sex ----------------------------------------------------------------------


def test_minimum_target_depends_on_sex() -> None:
    small_man = targets(user(height_cm=155, age=80, goal="lose"), 45.0)
    small_woman = targets(user(sex="female", height_cm=150, age=80, goal="lose"), 40.0)
    assert small_man is not None and small_man.kcal == 1500 and small_man.min_kcal == 1500
    assert small_woman is not None and small_woman.kcal == 1200
    assert profile_payload(user(sex="female"), [])["min_kcal"] == 1200


# --- 4. adults only -----------------------------------------------------------------------


def test_age_limit() -> None:
    assert parse_age("17") is None and parse_age("18") == 18
    assert age_too_young("16") and not age_too_young("abc") and not age_too_young("40")
    minor = user(age=15)
    assert targets(minor, 60.0) is None and bmr_kcal(minor, 60.0) is None
    assert protein_range(minor, 60.0) is None
    payload = profile_payload(minor, [WeightEntry(kg=60.0, recorded_at=datetime(2026, 12, 1))])
    assert "age" not in payload and "bmr_kcal_mifflin_st_jeor" not in payload


async def test_age_command_rejects_minors_with_its_own_message(db, settings) -> None:
    replies: list[str] = []

    async def reply(text: str) -> None:
        replies.append(text)

    pipeline = SimpleNamespace(user_language=lambda uid: _async("uk"))
    router = build_router(settings, db, pipeline, None)  # type: ignore[arg-type]
    cmd_age = next(h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_age")
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, first_name="Оля", username=None),
        chat=SimpleNamespace(id=-100, type="supergroup"),
        reply=reply,
    )
    await cmd_age(message, CommandObject(command="age", args="16"))
    await cmd_age(message, CommandObject(command="age", args="old"))
    await cmd_age(message, CommandObject(command="age", args="32"))
    assert "18+" in replies[0]
    assert "<code>/age 32</code>" in replies[1]
    async with db.session() as s:
        assert (await repo.get_user(s, 7)).age == 32


async def _async(value):
    return value


def test_migration_0006_clears_minor_ages_and_defaults_new_columns(tmp_path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0005_targets_usage_events")
    conn = sqlite3.connect(tmp_path / "m.db")
    conn.execute(
        "INSERT INTO users (id, chat_id, first_name, age, created_at) VALUES "
        "(1, -100, 'a', 16, '2026-12-01'), (2, -100, 'b', 30, '2026-12-01')"
    )
    conn.execute(
        "INSERT INTO meals (user_id, chat_id, message_id, source_message_ids, eaten_at, dish, "
        "kcal, protein_g, fat_g, carbs_g, macros_source, health_score, is_junk, kind) VALUES "
        "(2, -100, 1, '1', '2026-12-01', 'x', 500, 10, 10, 10, 'estimate', 5, 0, 'meal')"
    )
    conn.commit()
    conn.close()
    upgrade_to_head(ROOT / "migrations", url)
    engine = create_engine(url)
    with engine.connect() as c:
        ages = dict(c.execute(text("SELECT id, age FROM users")).all())
        row = c.execute(text("SELECT alcohol_g, fiber_g, meal_type FROM meals")).one()
        cond = c.execute(text("SELECT special_condition FROM users WHERE id = 2")).scalar()
    engine.dispose()
    assert ages == {1: None, 2: 30}
    assert tuple(row) == (0, 0, None) and cond is None


# --- 5, 9, 10. schemas -----------------------------------------------------------------------


def test_schemas_carry_alcohol_fibre_and_meal_type() -> None:
    for schema in (REVIEW_SCHEMA, CORRECT_SCHEMA, EXTRACT_SCHEMA):
        assert {"alcohol_g", "fiber_g"} <= set(schema["required"])
    assert REVIEW_SCHEMA["properties"]["meal_type"]["enum"] == ["main", "snack", "drink", "dessert"]
    assert "meal_type" in REVIEW_SCHEMA["required"]
    assert set(CORRECT_SCHEMA["properties"]) == set(MealCorrection.model_fields)
    assert "special_condition" in PROFILE_SCHEMA["required"]


async def test_pipeline_stores_alcohol_fibre_and_meal_type(db, settings, fake_bot) -> None:
    beer = review_json(
        dish="пиво",
        kcal=215,
        protein_g=2,
        fat_g=0,
        carbs_g=18,
        alcohol_g=20,
        fiber_g=0,
        meal_type="drink",
    )
    p, _ = make_pipeline(
        fake_bot, db, settings, [text_response(classify_json("food_photo")), text_response(beer)]
    )
    await p.process(meal(10))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert (row.alcohol_g, row.fiber_g, row.meal_type) == (20, 0, "drink")
    assert "Алкоголь: <b>20 г</b>" in fake_bot.sent[-1]["text"]


async def test_no_alcohol_line_without_alcohol(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("food_photo")), text_response(review_json(fiber_g=6))],
    )
    await p.process(meal(10))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert row.fiber_g == 6 and row.meal_type == "main"
    assert "Алкоголь" not in fake_bot.sent[-1]["text"]


async def test_fibre_from_the_screenshot_wins(db, settings, fake_bot) -> None:
    p, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [
            text_response(classify_json("food_photo", "meal_screenshot")),
            text_response(extract_json(kcal=600, fiber_g=9)),
            text_response(review_json(fiber_g=3)),
        ],
    )
    await p.process(meal(10, 11))
    async with db.session() as s:
        row = (await s.execute(select(Meal))).scalar_one()
    assert (row.kcal, row.fiber_g) == (600, 9)


async def test_totals_include_alcohol_and_fibre(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        a = await add_meal(s, 1, datetime(2026, 12, 2, 12, 0), 500)
        a.fiber_g, a.alcohol_g = 8, 0
        b = await add_meal(s, 1, datetime(2026, 12, 2, 19, 0), 300)
        b.fiber_g, b.alcohol_g = 1, 25
        await s.commit()
        totals = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
        # A summary without fibre keeps the meals' fibre; with fibre it replaces it.
        await repo.upsert_daily_summary(
            s, user_id=1, day=date(2026, 12, 2), kcal=2000, protein_g=1, fat_g=1, carbs_g=1
        )
        kept = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
        await repo.upsert_daily_summary(
            s,
            user_id=1,
            day=date(2026, 12, 2),
            kcal=2000,
            protein_g=1,
            fat_g=1,
            carbs_g=1,
            fiber_g=30,
        )
        replaced = await stats.daily_totals(s, 1, date(2026, 12, 2), CLOCK)
    assert (totals.fiber_g, totals.alcohol_g) == (9, 25)
    assert (kept.fiber_g, kept.alcohol_g) == (9, 25)
    assert replaced.fiber_g == 30
    assert "Алкоголь: 25 г" in format_today("Оля", totals, "uk")


# --- 7. complete days ---------------------------------------------------------------------


def test_complete_day_rules() -> None:
    assert stats.DayTotals(source="summary", kcal=300).is_complete(1800)
    assert not stats.DayTotals(source="meals", meals=1, kcal=2500).is_complete(1800)
    # Two meals but under 60% of the BMR: something wasn't logged.
    assert not stats.DayTotals(source="meals", meals=2, kcal=1000).is_complete(1800)
    assert stats.DayTotals(source="meals", meals=2, kcal=1080).is_complete(1800)
    assert stats.DayTotals(source="meals", meals=2, kcal=400).is_complete(None)


async def test_week_averages_complete_days_only(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        for hour in (8, 13, 19):
            m = await add_meal(s, 1, datetime(2026, 12, 10, hour, 0), 700)
            m.fiber_g = 10
        await add_meal(s, 1, datetime(2026, 12, 9, 12, 0), 420)  # one snack, incomplete
        await s.commit()
        week = await stats.week_stats(s, 1, date(2026, 12, 12), CLOCK, bmr=1800)
    assert len(week.logged_days) == 2 and len(week.complete_days) == 1
    assert (week.avg("kcal"), week.avg("fiber_g")) == (2100, 30)
    out = format_week("Оля", week, "uk")
    assert "Ср 09.12 — 420 ккал · <i>неповний</i>" in out
    assert "(повних днів: 1 із 2)" in out and "Клітковина в середньому: 30 г" in out
    only_partial = stats.WeekStats(days=week.days[:4], bmr=1800)
    assert "Повних днів поки нема" in format_week("Оля", only_partial, "uk")


# --- 6. observed maintenance --------------------------------------------------------------


def _days(kcal: int, n: int = 28) -> list[stats.DayTotals]:
    return [stats.DayTotals(kcal=kcal, meals=3, source="meals") for _ in range(n)]


def _weights(start_kg: float, end_kg: float, n_days: int = 28, step: int = 2) -> list[WeightEntry]:
    t0 = datetime(2026, 11, 1, 8, 0)
    return [
        WeightEntry(kg=start_kg + (end_kg - start_kg) * d / n_days, recorded_at=t0 + timedelta(d))
        for d in range(0, n_days + 1, step)
    ]


def test_maintenance_from_intake_and_weight_trend() -> None:
    # 2500 kcal a day while losing 1 kg in 28 days: 2500 + 7700 / 28 = 2775.
    assert estimated_maintenance(_days(2500), _weights(90, 89), bmr=1800) == 2775
    # Stable weight: maintenance is what they eat.
    assert estimated_maintenance(_days(2300), _weights(80, 80), bmr=1800) == 2300
    # The counted share of workouts is left out (targets() adds it back on workout days).
    days = _days(2500)
    for d in days[::2]:
        d.burned_kcal = 400
    assert estimated_maintenance(days, _weights(90, 89), bmr=1800, eatback=0.5) == 2675


def test_maintenance_needs_enough_data() -> None:
    assert estimated_maintenance(_days(2500, 13), _weights(90, 89), bmr=1800) is None
    assert estimated_maintenance(_days(2500), _weights(90, 89)[:3], bmr=1800) is None
    # Four weigh-ins, but all within 10 days.
    assert estimated_maintenance(_days(2500), _weights(90, 89.5, 10, 3), bmr=1800) is None
    assert estimated_maintenance(_days(2500), _weights(90, 89), bmr=None) is None
    # Incomplete days don't count.
    partial = [stats.DayTotals(kcal=600, meals=1, source="meals") for _ in range(28)]
    assert estimated_maintenance(partial, _weights(90, 89), bmr=1800) is None


def test_maintenance_is_clamped() -> None:
    assert estimated_maintenance(_days(1500), _weights(80, 82), bmr=1800) == round(1800 * 1.1)
    assert estimated_maintenance(_days(6000), _weights(80, 76), bmr=1800) == 1800 * 2.5


async def test_observed_maintenance_feeds_the_target(db) -> None:
    today = date(2026, 12, 17)
    async with db.session() as s:
        u = await add_user(s, 1)
        u.age, u.height_cm, u.sex, u.goal = 30, 180, "male", "lose"
        for d in range(1, 29):
            day = today - timedelta(days=d)
            for hour in (8, 18):
                await add_meal(s, 1, datetime(day.year, day.month, day.day, hour, 0), 1250)
        for i, d in enumerate(range(28, 0, -4)):
            day = today - timedelta(days=d)
            at = datetime(day.year, day.month, day.day, 7, 0)
            s.add(WeightEntry(user_id=1, kg=90 - i * 0.15, recorded_at=at))
        await s.commit()
        entries = await repo.weights(s, 1)
        observed = await observed_maintenance(s, u, entries, today, CLOCK)
    assert observed is not None and 2700 < observed < 2800
    t = targets(u, entries[-1].kg, observed_maintenance=observed)
    assert t is not None and t.source == "observed" and t.maintenance_kcal == observed
    payload = profile_payload(u, entries, observed_maintenance=observed)
    assert payload["observed_maintenance_kcal"] == observed
    today_text = format_today("Оля", stats.DayTotals(kcal=900, meals=1, source="meals"), "uk", t)
    assert "реальними даними" in today_text
    assert "реальними даними" in format_profile(u, entries, "uk", t)


# --- 11, 12. reference weight, protein ranges, fibre ---------------------------------------


def test_reference_weight() -> None:
    assert reference_weight(user(), 70.0) == 70.0
    assert round(reference_weight(user(), 130.0), 1) == 87.5
    assert reference_weight(user(height_cm=None), 130.0) == 130.0


def test_protein_range_by_goal_training_and_age() -> None:
    assert protein_range(user(), 80.0) == _r(96, 112, 128)
    trains = user(activity_factor_work=1.2, activity_factor_total=1.55)
    assert protein_range(trains, 80.0) == _r(96, 128, 128)
    assert protein_range(user(goal="lose"), 80.0) == _r(128, 144, 176)
    assert protein_range(user(goal="gain"), 80.0) == _r(128, 144, 176)
    older = protein_range(user(age=70), 80.0)
    assert older is not None and older.min_g >= round(80 * 1.2)


def _r(lo: int, target: int, hi: int) -> ProteinRange:
    return ProteinRange(lo, target, hi)


def test_fibre_target() -> None:
    assert fiber_target_g(1500) == 25
    assert fiber_target_g(2500) == 35


# --- 13. special conditions ---------------------------------------------------------------


def test_special_condition_means_maintenance_and_no_upsell() -> None:
    pregnant = user(sex="female", height_cm=165, goal="lose", special_condition="pregnant")
    pregnant.activity_factor_work, pregnant.activity_factor_total = 1.2, 1.55
    t = targets(pregnant, 65.0)
    assert t is not None and t.goal == "maintain" and t.goal_adjust_kcal == 0
    assert t.special_condition == "pregnant"
    # Training would lift maintain protein to 1.6 g/kg; not with a condition.
    assert t.protein is not None and t.protein.target_g == round(65 * 1.4)
    medical = targets(user(goal="lose", special_condition="medical"), 90.0)
    assert medical is not None and medical.protein is None and medical.goal == "maintain"
    payload = profile_payload(
        user(special_condition="medical"),
        [WeightEntry(kg=90.0, recorded_at=datetime(2026, 12, 1))],
    )
    assert payload["special_condition"] == "medical" and "daily_protein_target_g" not in payload
    text = format_today("Оля", stats.DayTotals(kcal=900, meals=1, source="meals"), "uk", t)
    assert "лікарем" in text and "лікарем" in format_profile(pregnant, [], "uk", t)
    assert "special_condition" not in profile_payload(user(special_condition="none"), [])


async def test_refresh_and_backfill_read_the_special_condition(db, settings) -> None:
    reply = {
        "activity_factor_work": 1.2,
        "activity_factor_total": 1.2,
        "goal": "lose",
        "special_condition": "breastfeeding",
    }
    client = FakeClient([text_response(json.dumps(reply)), text_response(json.dumps(reply))])
    analyzer = Analyzer(LLMClient(client, ModelRouter(settings)), Prompts.load(ROOT / "prompts"))  # type: ignore[arg-type]
    u = user(about="годую грудьми")
    await refresh_factors(u, analyzer)
    assert u.special_condition == "breastfeeding"
    async with db.session() as s:
        old = await add_user(s, 1)
        # Factors read before special_condition existed: refreshed once more.
        old.about, old.activity_factor_total, old.goal = "годую", 1.2, "lose"
        await s.commit()
    assert await backfill_factors(db, analyzer) == 1
    assert await backfill_factors(db, analyzer) == 0
    async with db.session() as s:
        assert (await s.get(User, 1)).special_condition == "breastfeeding"
