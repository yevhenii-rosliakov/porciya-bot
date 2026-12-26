"""User profile: what Claude is told about a person, and weight-change maths."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import available_timezones

from .db.models import User, WeightEntry

MIN_KG, MAX_KG = 20.0, 400.0
# The targets are adult formulas (Mifflin-St Jeor, adult protein and calorie floors). For
# teenagers growth changes everything, so the bot doesn't store or use an age under 18.
MIN_AGE, MAX_AGE = 18, 120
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
# Energy in a kilogram of body weight lost or gained (mostly fat, some water and lean mass).
KCAL_PER_KG = 7700

# Goal adjustment, as a share of maintenance so it scales with the person (see
# goal_adjust_kcal for the reasoning).
CUT_SHARE = 0.20
# Never a deficit that would lose more than this share of body weight a week...
MAX_WEEKLY_LOSS_SHARE = 0.01
# ...nor more than this many kcal a day, however big the person is.
MAX_DEFICIT_KCAL = 1000
SURPLUS_SHARE = 0.10
MIN_SURPLUS_KCAL, MAX_SURPLUS_KCAL = 150, 500
# Lowest daily target the bot will ever give, by sex.
MIN_TARGET_KCAL = {"female": 1200, "male": 1500}

# Share of workout kcal (from watches and apps) added to the day's budget, by default.
# Trackers overstate burned calories by 30–90%, so eating all of them back stalls a cut.
DEFAULT_WORKOUT_EATBACK = 0.5

# Protein, g per kg of reference weight: (min, target, max) per goal.
PROTEIN_G_PER_KG = {
    "maintain": (1.2, 1.4, 1.6),
    "lose": (1.6, 1.8, 2.2),
    "gain": (1.6, 1.8, 2.2),
}
# Maintaining with regular training: the top of the maintain range.
PROTEIN_TRAINING_G_PER_KG = 1.6
# Older adults lose muscle faster: never below this, whatever the goal.
OLDER_AGE = 65
OLDER_MIN_PROTEIN_G_PER_KG = 1.2
# Above this BMI, weight-based targets are counted on the weight at this BMI (lean mass,
# not fat, needs protein and drives energy use).
REFERENCE_BMI_CAP = 27
# Fibre: 14 g per 1000 kcal of the daily target, but never below 25 g.
FIBER_G_PER_1000_KCAL = 14
MIN_FIBER_G = 25

# Read off /about: a pregnancy, breastfeeding or a condition where a doctor should set the
# diet. Anything but "none" means no deficit and no protein upsell.
SPECIAL_CONDITIONS = ("none", "pregnant", "breastfeeding", "medical")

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


def _int_or_none(raw: str | None) -> int | None:
    try:
        return int((raw or "").strip())
    except ValueError:
        return None


def parse_age(raw: str | None) -> int | None:
    """An adult age (``MIN_AGE``..``MAX_AGE``), or None."""
    age = _int_or_none(raw)
    return age if age is not None and MIN_AGE <= age <= MAX_AGE else None


def age_too_young(raw: str | None) -> bool:
    """A real age under ``MIN_AGE``: gets its own message, not the usage hint."""
    age = _int_or_none(raw)
    return age is not None and 0 < age < MIN_AGE


def is_adult(user: User | None) -> bool:
    """Age known and at least ``MIN_AGE`` (old rows may still hold a younger age)."""
    return user is not None and user.age is not None and user.age >= MIN_AGE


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


@lru_cache(maxsize=1)
def _timezones() -> dict[str, str]:
    return {name.lower(): name for name in available_timezones()}


def parse_timezone(raw: str | None) -> str | None:
    """'europe/kyiv', 'America/New York' -> the IANA name, or None if there's no such zone."""
    return _timezones().get("_".join((raw or "").split()).lower())


def bmr_kcal(user: User | None, kg: float | None) -> int | None:
    """Basal metabolic rate by Mifflin-St Jeor, or None if a number is missing."""
    if user is None or kg is None or not is_adult(user) or not user.height_cm:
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


def has_condition(user: User | None) -> bool:
    """Pregnant, breastfeeding or a medical condition (see ``SPECIAL_CONDITIONS``)."""
    return user is not None and user.special_condition in SPECIAL_CONDITIONS[1:]


def effective_goal(user: User | None) -> str:
    """The weight goal the maths uses: always ``maintain`` with a special condition."""
    if user is None or has_condition(user) or user.goal not in GOALS:
        return "maintain"
    return user.goal


def reference_weight(user: User | None, kg: float) -> float:
    """Weight for weight-based targets: above BMI 27 it's the weight at BMI 27.

    Fat needs little protein and burns little energy, so "g or kcal per kg" on the raw
    weight overshoots for heavy people. Without a height there's nothing to cap with."""
    if user is not None and user.height_cm:
        m = user.height_cm / 100
        return min(kg, REFERENCE_BMI_CAP * m * m)
    return kg


def goal_adjust_kcal(goal: str, maintenance: int, kg: float) -> int:
    """Daily kcal added to maintenance for the goal (negative for a cut).

    A fixed −500/+300 is a crash diet for a small woman and barely a dent for a big man,
    so it's a share of maintenance instead:

    - ``lose``: −20% of maintenance, a moderate cut people can hold for months. Capped so
      the person loses at most ~1% of body weight a week (faster loss eats muscle) and
      never by more than 1000 kcal a day.
    - ``gain``: +10% of maintenance, clamped to 150–500 kcal: enough to build muscle,
      not so much that most of the gain is fat.
    - ``maintain``: 0.
    """
    if goal == "lose":
        weekly_cap = kg * MAX_WEEKLY_LOSS_SHARE * KCAL_PER_KG / 7
        return -round(min(maintenance * CUT_SHARE, weekly_cap, MAX_DEFICIT_KCAL))
    if goal == "gain":
        return round(min(MAX_SURPLUS_KCAL, max(MIN_SURPLUS_KCAL, maintenance * SURPLUS_SHARE)))
    return 0


@dataclass(frozen=True)
class ProteinRange:
    """Daily protein in g: what to aim for and the sensible range around it."""

    min_g: int
    target_g: int
    max_g: int


def protein_range(user: User | None, kg: float | None) -> ProteinRange | None:
    """Daily protein by goal and age, on the reference weight; None when it shouldn't be
    given (no weight, under 18, or a medical condition where a doctor sets it: kidney
    disease needs less protein, and the bot can't tell which condition it is)."""
    if kg is None or (user is not None and user.age is not None and user.age < MIN_AGE):
        return None
    if user is not None and user.special_condition == "medical":
        return None
    goal = effective_goal(user)
    low, target, high = PROTEIN_G_PER_KG[goal]
    trains = (
        user is not None
        and user.activity_factor_total is not None
        and user.activity_factor_total > (user.activity_factor_work or DEFAULT_ACTIVITY_FACTOR)
    )
    # Training on maintenance: the top of the range. Not with a special condition: no
    # protein upsell beyond what maintenance needs anyway.
    if goal == "maintain" and trains and not has_condition(user):
        target = PROTEIN_TRAINING_G_PER_KG
    if user is not None and user.age is not None and user.age >= OLDER_AGE:
        low = max(low, OLDER_MIN_PROTEIN_G_PER_KG)
        target = max(target, OLDER_MIN_PROTEIN_G_PER_KG)
    ref = reference_weight(user, kg)
    return ProteinRange(round(ref * low), round(ref * target), round(ref * high))


def protein_target_g(user: User | None, kg: float | None) -> int | None:
    rng = protein_range(user, kg)
    return rng.target_g if rng else None


def fiber_target_g(kcal: int) -> int:
    return max(MIN_FIBER_G, round(kcal / 1000 * FIBER_G_PER_1000_KCAL))


@dataclass(frozen=True)
class Targets:
    """What the person should eat today. ``kcal`` already includes today's workouts."""

    kcal: int
    protein: ProteinRange | None
    fiber_g: int
    # Pieces, so replies and /today can explain the number.
    maintenance_kcal: int
    # "formula" (BMR × activity factor) or "observed" (real intake vs the weight trend).
    source: str
    goal_adjust_kcal: int
    base_kcal: int
    min_kcal: int
    burned_kcal: int
    # The share of ``burned_kcal`` actually added to the budget (see the eat-back factor).
    burned_counted_kcal: int
    goal: str
    special_condition: str | None = None

    @property
    def protein_g(self) -> int | None:
        return self.protein.target_g if self.protein else None

    @property
    def protein_min_g(self) -> int | None:
        return self.protein.min_g if self.protein else None

    @property
    def protein_max_g(self) -> int | None:
        return self.protein.max_g if self.protein else None


def targets(
    user: User | None,
    kg: float | None,
    burned_today: int = 0,
    *,
    eatback: float = DEFAULT_WORKOUT_EATBACK,
    observed_maintenance: int | None = None,
) -> Targets | None:
    """Today's calorie target (and protein, fibre), or None when the BMR can't be computed.

    Maintenance is the observed one when there's enough data (see maintenance.py: it
    already leaves out the counted share of workouts), else Mifflin-St Jeor BMR × activity
    factor. Then the goal adjustment, the floor by sex, and ``eatback`` × the calories
    burned in workouts today.

    On a day with burned kcal only the work/daily-movement factor is used, so training
    isn't counted twice; otherwise the factor that includes regular training. That holds
    for a day-summary screenshot's burned total too: apps often fold steps into it, and
    the work factor is the part of the formula that covers steps.
    """
    bmr = bmr_kcal(user, kg)
    if bmr is None or user is None or kg is None:
        return None
    burned = max(0, burned_today)
    if observed_maintenance is not None:
        maintenance, source = observed_maintenance, "observed"
    else:
        if burned > 0:
            factor = user.activity_factor_work or DEFAULT_ACTIVITY_FACTOR
        else:
            factor = (
                user.activity_factor_total or user.activity_factor_work or DEFAULT_ACTIVITY_FACTOR
            )
        maintenance, source = round(bmr * factor), "formula"
    goal = effective_goal(user)
    adjust = goal_adjust_kcal(goal, maintenance, kg)
    floor = MIN_TARGET_KCAL[user.sex or "female"]
    base = max(floor, maintenance + adjust)
    counted = round(burned * min(1.0, max(0.0, eatback)))
    kcal = base + counted
    return Targets(
        kcal=kcal,
        protein=protein_range(user, kg),
        fiber_g=fiber_target_g(kcal),
        maintenance_kcal=maintenance,
        source=source,
        goal_adjust_kcal=adjust,
        base_kcal=base,
        min_kcal=floor,
        burned_kcal=burned,
        burned_counted_kcal=counted,
        goal=goal,
        special_condition=user.special_condition if has_condition(user) else None,
    )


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
    user: User | None,
    entries: list[WeightEntry],
    burned_today: int = 0,
    *,
    eatback: float = DEFAULT_WORKOUT_EATBACK,
    observed_maintenance: int | None = None,
) -> dict[str, Any]:
    """Profile for the model's context. Only filled-in fields are included.

    Every number the bot computes goes in here, so the model reads it instead of doing
    the arithmetic, and its number is the same one /today shows."""
    out: dict[str, Any] = {}
    if user is not None:
        # An age under 18 (old rows) is never sent: the adult maths doesn't apply.
        if is_adult(user):
            out["age"] = user.age
        if user.sex:
            out["sex"] = user.sex
        if user.height_cm:
            out["height_cm"] = user.height_cm
        if user.activity:
            out["daily_activity"] = user.activity
        if user.about:
            out["about_me"] = user.about
        if has_condition(user):
            out["special_condition"] = user.special_condition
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
    if kg is not None:
        out["reference_weight_kg"] = round(reference_weight(user, kg), 1)
    if user is not None and user.sex in SEXES:
        out["min_kcal"] = MIN_TARGET_KCAL[user.sex]
    bmr = bmr_kcal(user, kg)
    if bmr is not None:
        out["bmr_kcal_mifflin_st_jeor"] = bmr
    target = targets(
        user, kg, burned_today, eatback=eatback, observed_maintenance=observed_maintenance
    )
    if target is not None:
        out["daily_kcal_target_today"] = target.kcal
        out["daily_kcal_target_goal"] = target.goal
        out["maintenance_kcal"] = target.maintenance_kcal
        out["maintenance_source"] = target.source
        if target.source == "observed":
            out["observed_maintenance_kcal"] = target.maintenance_kcal
        if target.burned_kcal:
            out["workout_kcal_burned_today"] = target.burned_kcal
            out["workout_kcal_counted_in_target"] = target.burned_counted_kcal
        out["daily_fiber_target_g"] = target.fiber_g
    protein = protein_range(user, kg)
    if protein is not None:
        out["daily_protein_target_g"] = protein.target_g
        out["daily_protein_range_g"] = [protein.min_g, protein.max_g]
    return out
