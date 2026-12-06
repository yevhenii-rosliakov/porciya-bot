"""User profile: what Claude is told about a person, and weight-change maths."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db.models import User, WeightEntry

MIN_KG, MAX_KG = 20.0, 400.0
MIN_AGE, MAX_AGE = 10, 120
MIN_CM, MAX_CM = 100, 250
SEXES = ("male", "female")
_SEX_WORDS = {
    "male": {"m", "male", "man", "ч", "чол", "чоловік", "чоловіча", "хлопець", "м", "муж"},
    "female": {"f", "female", "woman", "ж", "жін", "жінка", "жіноча", "дівчина"},
}
MAX_TEXT = 500
# Weigh-ins sent to Claude (the newest ones), enough to see a trend.
WEIGHT_TREND_SIZE = 5


def parse_weight(raw: str | None) -> float | None:
    """'102', '102.5', '102,5 кг' -> kg, or None if it isn't a plausible weight."""
    if not raw:
        return None
    token = raw.strip().split()[0].replace(",", ".")
    for suffix in ("кг", "kg"):
        token = token.removesuffix(suffix)
    try:
        kg = round(float(token), 1)
    except ValueError:
        return None
    return kg if MIN_KG <= kg <= MAX_KG else None


def parse_age(raw: str | None) -> int | None:
    try:
        age = int((raw or "").strip())
    except ValueError:
        return None
    return age if MIN_AGE <= age <= MAX_AGE else None


def parse_height(raw: str | None) -> int | None:
    """'180', '180 см', '1.80', '1,8 м' -> cm, or None if it isn't a plausible height."""
    if not raw:
        return None
    token = raw.strip().split()[0].replace(",", ".")
    for suffix in ("см", "cm", "м", "m"):
        token = token.removesuffix(suffix)
    try:
        value = float(token)
    except ValueError:
        return None
    cm = round(value * 100) if value < 3 else round(value)
    return cm if MIN_CM <= cm <= MAX_CM else None


def parse_sex(raw: str | None) -> str | None:
    """'ч', 'чоловік', 'm' -> 'male'; 'ж', 'жінка', 'f' -> 'female'; else None."""
    word = (raw or "").strip().lower().rstrip(".")
    for sex, words in _SEX_WORDS.items():
        if word in words:
            return sex
    return None


def bmr_kcal(user: User | None, kg: float | None) -> int | None:
    """Basal metabolic rate by Mifflin-St Jeor, or None if a number is missing."""
    if user is None or kg is None or not user.age or not user.height_cm:
        return None
    if user.sex not in SEXES:
        return None
    base = 10 * kg + 6.25 * user.height_cm - 5 * user.age
    return round(base + (5 if user.sex == "male" else -161))


def clean_text(raw: str | None) -> str:
    return " ".join((raw or "").split())[:MAX_TEXT]


@dataclass
class WeightChange:
    kg: float
    prev_kg: float | None = None
    first_kg: float | None = None

    @staticmethod
    def _pct(delta: float, base: float) -> float:
        return round(delta / base * 100, 1)

    @property
    def delta_prev(self) -> float | None:
        return None if self.prev_kg is None else round(self.kg - self.prev_kg, 1)

    @property
    def pct_prev(self) -> float | None:
        d = self.delta_prev
        return None if d is None or self.prev_kg is None else self._pct(d, self.prev_kg)

    @property
    def delta_first(self) -> float | None:
        return None if self.first_kg is None else round(self.kg - self.first_kg, 1)

    @property
    def pct_first(self) -> float | None:
        d = self.delta_first
        return None if d is None or self.first_kg is None else self._pct(d, self.first_kg)


def weight_change(entries: list[WeightEntry]) -> WeightChange | None:
    """Change of the newest weigh-in vs the previous one and vs the first one (oldest first)."""
    if not entries:
        return None
    change = WeightChange(kg=entries[-1].kg)
    if len(entries) >= 2:
        change.prev_kg = entries[-2].kg
    if len(entries) >= 3:
        change.first_kg = entries[0].kg
    return change


def profile_payload(user: User | None, entries: list[WeightEntry]) -> dict[str, Any]:
    """Profile for the model's context. Only filled-in fields are included."""
    out: dict[str, Any] = {}
    if user is not None:
        if user.age:
            out["age"] = user.age
        if user.sex:
            out["sex"] = user.sex
        if user.height_cm:
            out["height_cm"] = user.height_cm
        if user.activity:
            out["daily_activity"] = user.activity
        if user.about:
            out["about_me"] = user.about
    if entries:
        out["weight_kg"] = entries[-1].kg
        out["weight_history"] = [
            {"date": e.recorded_at.date().isoformat(), "kg": e.kg}
            for e in entries[-WEIGHT_TREND_SIZE:]
        ]
        if len(entries) > 1:
            out["weight_change_since_first_kg"] = round(entries[-1].kg - entries[0].kg, 1)
    # Computed here so the model doesn't do the arithmetic; it applies the activity factor.
    bmr = bmr_kcal(user, entries[-1].kg if entries else None)
    if bmr is not None:
        out["bmr_kcal_mifflin_st_jeor"] = bmr
    return out
