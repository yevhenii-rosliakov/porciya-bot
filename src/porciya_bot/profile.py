"""User profile: what Claude is told about a person, and weight-change maths."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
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

# Activity factor when /activity says nothing usable (sedentary).
DEFAULT_ACTIVITY_FACTOR = 1.2
ACTIVITY_FACTORS = (1.2, 1.375, 1.55, 1.725, 1.9)
GOALS = ("lose", "gain", "maintain")
GOAL_ADJUST_KCAL = {"lose": -500, "gain": 300, "maintain": 0}
MIN_TARGET_KCAL = 1200
PROTEIN_G_PER_KG = 1.6
# Above this BMI protein is counted on the weight at this BMI (lean mass, not fat, needs it).
PROTEIN_BMI_CAP = 27
# Weigh-ins averaged for the trend (a month): water and salt swing a single weigh-in by
# 1–2 kg, and a week of averages is still noisy for people who weigh in rarely.
TREND_DAYS = 30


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


def snap_factor(value: float | None) -> float | None:
    """The nearest standard activity factor (the model may answer 1.4 or 2.5)."""
    if value is None or value <= 0:
        return None
    return min(ACTIVITY_FACTORS, key=lambda f: abs(f - value))


@dataclass(frozen=True)
class Targets:
    """What the person should eat today. ``kcal`` already includes today's workouts."""

    kcal: int
    protein_g: int | None
    # Pieces, so replies and /today can explain the number.
    base_kcal: int
    burned_kcal: int
    goal: str


def targets(user: User | None, kg: float | None, burned_today: int = 0) -> Targets | None:
    """Today's calorie target (and protein), or None when the BMR can't be computed.

    Mifflin-St Jeor BMR × activity factor, ± the goal, + calories burned in logged
    workouts. On a day with logged workouts only the work/daily-movement factor is used, so
    training isn't counted twice; otherwise the factor that includes regular training.
    """
    bmr = bmr_kcal(user, kg)
    if bmr is None or user is None or kg is None:
        return None
    if burned_today > 0:
        factor = user.activity_factor_work or DEFAULT_ACTIVITY_FACTOR
    else:
        factor = user.activity_factor_total or user.activity_factor_work or DEFAULT_ACTIVITY_FACTOR
    goal = user.goal if user.goal in GOALS else "maintain"
    base = max(MIN_TARGET_KCAL, round(bmr * factor) + GOAL_ADJUST_KCAL[goal])
    return Targets(
        kcal=base + max(0, burned_today),
        protein_g=protein_target_g(user, kg),
        base_kcal=base,
        burned_kcal=max(0, burned_today),
        goal=goal,
    )


def protein_target_g(user: User | None, kg: float | None) -> int | None:
    if kg is None:
        return None
    ref = kg
    if user is not None and user.height_cm:
        m = user.height_cm / 100
        ref = min(kg, PROTEIN_BMI_CAP * m * m)
    return round(ref * PROTEIN_G_PER_KG)


@dataclass(frozen=True)
class WeightTrend:
    """Average of the last ``TREND_DAYS`` days of weigh-ins vs the ``TREND_DAYS`` before."""

    avg_kg: float
    prev_avg_kg: float | None

    @property
    def delta(self) -> float | None:
        return None if self.prev_avg_kg is None else round(self.avg_kg - self.prev_avg_kg, 1)


def weight_trend(entries: list[WeightEntry], now: datetime | None = None) -> WeightTrend | None:
    """None unless there are at least two weigh-ins in the last ``TREND_DAYS`` days, or
    one there and one in the period before (one weigh-in averages nothing)."""
    if not entries:
        return None
    end = now or entries[-1].recorded_at
    period = timedelta(days=TREND_DAYS)
    last = [e.kg for e in entries if end - period < e.recorded_at <= end]
    before = [e.kg for e in entries if end - 2 * period < e.recorded_at <= end - period]
    if not last or (len(last) < 2 and not before):
        return None
    return WeightTrend(
        avg_kg=round(sum(last) / len(last), 1),
        prev_avg_kg=round(sum(before) / len(before), 1) if before else None,
    )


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


def profile_payload(
    user: User | None, entries: list[WeightEntry], burned_today: int = 0
) -> dict[str, Any]:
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
        trend = weight_trend(entries)
        if trend is not None:
            out["weight_30day_average_kg"] = trend.avg_kg
            if trend.delta is not None:
                out["weight_30day_average_change_vs_previous_30days_kg"] = trend.delta
    kg = entries[-1].kg if entries else None
    # Computed here so the model doesn't do the arithmetic, and so its number is the same
    # one /today shows.
    bmr = bmr_kcal(user, kg)
    if bmr is not None:
        out["bmr_kcal_mifflin_st_jeor"] = bmr
    target = targets(user, kg, burned_today)
    if target is not None:
        out["daily_kcal_target_today"] = target.kcal
        out["daily_kcal_target_goal"] = target.goal
    protein = protein_target_g(user, kg)
    if protein is not None:
        out["daily_protein_target_g"] = protein
    return out
