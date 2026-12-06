from __future__ import annotations

from datetime import date, datetime

from porciya_bot.db import repo
from porciya_bot.db.models import User, WeightEntry
from porciya_bot.formatting import fmt_signed, format_profile, format_weight
from porciya_bot.profile import (
    WeightChange,
    bmr_kcal,
    parse_age,
    parse_height,
    parse_sex,
    parse_weight,
    profile_payload,
    weight_change,
)

from .helpers import add_user


def w(kg: float, day: int = 1) -> WeightEntry:
    return WeightEntry(user_id=1, kg=kg, recorded_at=datetime(2026, 12, day, 8, 0))


def test_parse_weight_and_age() -> None:
    assert parse_weight("102") == 102.0
    assert parse_weight("101,5 кг") == 101.5
    assert parse_weight("99.4kg") == 99.4
    assert parse_weight("abc") is None
    assert parse_weight("5") is None
    assert parse_weight(None) is None
    assert parse_age("32") == 32
    assert parse_age("3") is None
    assert parse_age("old") is None


def test_weight_change_vs_previous_and_first() -> None:
    assert weight_change([]) is None
    one = weight_change([w(104)])
    assert one is not None and one.prev_kg is None and one.first_kg is None
    two = weight_change([w(104), w(102)])
    assert two is not None
    assert (two.delta_prev, two.pct_prev, two.first_kg) == (-2.0, -1.9, None)
    three = weight_change([w(110), w(104), w(105)])
    assert three is not None
    assert (three.delta_prev, three.pct_prev) == (1.0, 1.0)
    assert (three.delta_first, three.pct_first) == (-5.0, -4.5)


def test_format_weight_messages() -> None:
    assert "102 кг" in format_weight(WeightChange(kg=102), None, "uk")
    lost = format_weight(WeightChange(kg=102, prev_kg=104), date(2026, 12, 1), "uk")
    assert "📉" in lost and "−2 кг (−1.9%)" in lost and "01.12" in lost
    gained = format_weight(WeightChange(kg=105, prev_kg=104, first_kg=110), date(2026, 12, 1), "uk")
    assert "📈" in gained and "+1 кг (+1%)" in gained and "Від початку (110 кг)" in gained
    same = format_weight(WeightChange(kg=104, prev_kg=104), date(2026, 12, 1), "uk")
    assert "без змін" in same
    assert fmt_signed(-0.04) == "0"


def test_profile_payload_and_card() -> None:
    assert profile_payload(None, []) == {}
    user = User(id=1, chat_id=-100, first_name="Оля", age=32, activity="офіс", about=None)
    payload = profile_payload(user, [w(110, 1), w(104, 2)])
    assert payload["age"] == 32 and payload["daily_activity"] == "офіс"
    assert "about_me" not in payload
    assert payload["weight_kg"] == 104
    assert payload["weight_change_since_first_kg"] == -6
    assert payload["weight_history"][0] == {"date": "2026-12-01", "kg": 110}
    card = format_profile(user, [w(110, 1), w(104, 2)], "uk")
    assert "32" in card and "104 кг" in card and "−6 кг від початку" in card
    assert "не вказано" in card  # about


def test_parse_height_and_sex() -> None:
    assert parse_height("180") == 180
    assert parse_height("180 см") == 180
    assert parse_height("175cm") == 175
    assert parse_height("1.80") == 180
    assert parse_height("1,8 м") == 180
    assert parse_height("50") is None
    assert parse_height("tall") is None
    assert parse_height(None) is None
    assert parse_sex("ч") == parse_sex("Чоловік") == parse_sex("m") == "male"
    assert parse_sex("ж") == parse_sex("жінка.") == parse_sex("F") == "female"
    assert parse_sex("?") is None and parse_sex(None) is None


def test_bmr_needs_every_number() -> None:
    man = User(id=1, chat_id=-100, age=30, height_cm=180, sex="male")
    # 10*80 + 6.25*180 - 5*30 + 5
    assert bmr_kcal(man, 80) == 1780
    woman = User(id=2, chat_id=-100, age=30, height_cm=165, sex="female")
    assert bmr_kcal(woman, 60) == round(600 + 6.25 * 165 - 150 - 161)
    assert bmr_kcal(man, None) is None
    assert bmr_kcal(User(id=3, chat_id=-100, age=30, height_cm=180), 80) is None


def test_profile_payload_has_height_sex_and_bmr() -> None:
    user = User(id=1, chat_id=-100, first_name="Ігор", age=30, height_cm=180, sex="male")
    payload = profile_payload(user, [w(80, 1)])
    assert (payload["sex"], payload["height_cm"]) == ("male", 180)
    assert payload["bmr_kcal_mifflin_st_jeor"] == 1780
    assert "bmr_kcal_mifflin_st_jeor" not in profile_payload(user, [])
    card = format_profile(user, [w(80, 1)], "uk")
    assert "180 см" in card and "чоловіча" in card


async def test_weights_are_ordered_oldest_first(db) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        await repo.add_weight(s, 1, 100.0)
        await repo.add_weight(s, 1, 99.0)
        await s.commit()
        rows = await repo.weights(s, 1)
    assert [r.kg for r in rows] == [100.0, 99.0]
