"""Render daily totals into localized chat messages."""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date

from .db.models import User, WeightEntry
from .db.stats import DayTotals, WeekStats
from .i18n import raw, t
from .leaderboard import Standing
from .profile import Targets, WeightChange, WeightTrend


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def format_today(name: str, totals: DayTotals, lang: str, target: Targets | None = None) -> str:
    if totals.source == "none" and not totals.burned_kcal:
        lines = [t("today.nothing", lang)]
        if target is not None:
            lines.append(t("today.target_left", lang, target=target.kcal, left=target.kcal))
        return "\n".join(lines)
    lines = [
        t("today.header", lang, name=esc(name)),
        t(
            "today.line",
            lang,
            kcal=totals.kcal,
            protein=totals.protein_g,
            fat=totals.fat_g,
            carbs=totals.carbs_g,
        ),
        t("today.meals", lang, count=totals.meals),
    ]
    if totals.alcohol_g:
        lines.append(t("today.alcohol", lang, alcohol=totals.alcohol_g))
    if totals.burned_kcal:
        if target is not None:
            lines.append(
                t(
                    "today.burned_counted",
                    lang,
                    kcal=totals.burned_kcal,
                    counted=target.burned_counted_kcal,
                )
            )
        else:
            lines.append(t("today.burned", lang, kcal=totals.burned_kcal))
    if target is not None:
        left = target.kcal - totals.kcal
        if left >= 0:
            lines.append(t("today.target_left", lang, target=target.kcal, left=left))
        else:
            lines.append(t("today.target_over", lang, target=target.kcal, over=-left))
        if target.source == "observed":
            lines.append(t("profile.target_observed", lang, kcal=target.maintenance_kcal))
        if target.protein_g:
            lines.append(
                t("today.protein", lang, protein=totals.protein_g, target=target.protein_g)
            )
        lines.append(t("today.fiber", lang, fiber=totals.fiber_g, target=target.fiber_g))
        if target.special_condition:
            lines.append(t("profile.special_note", lang))
    else:
        lines.append(t("today.no_target", lang))
    if totals.source == "summary":
        if totals.after_summary:
            lines.append(t("today.source_summary_plus", lang, count=totals.after_summary))
        else:
            lines.append(t("today.source_summary", lang))
    return "\n".join(lines)


def format_trend(trend: WeightTrend | None, lang: str) -> str | None:
    if trend is None:
        return None
    if trend.delta is None:
        return t("weight.trend", lang, avg=fmt_kg(trend.avg_kg))
    return t(
        "weight.trend_change",
        lang,
        avg=fmt_kg(trend.avg_kg),
        prev=fmt_kg(trend.prev_avg_kg or 0),
        delta=fmt_signed(trend.delta),
    )


def format_week(
    name: str,
    week: WeekStats,
    lang: str,
    target: Targets | None = None,
    trend: WeightTrend | None = None,
) -> str:
    logged = week.logged_days
    complete = week.complete_days
    if not logged and not week.workouts:
        return t("week.nothing", lang)
    weekdays = raw("week.weekdays", lang) or ["1", "2", "3", "4", "5", "6", "7"]
    lines = [t("week.header", lang, name=esc(name)), ""]
    for day, totals in week.days:
        label = f"{weekdays[day.weekday()]} {day.strftime('%d.%m')}"
        if totals.source == "none":
            lines.append(t("week.day_empty", lang, day=label))
        elif not totals.is_complete(week.bmr):
            lines.append(t("week.day_incomplete", lang, day=label, kcal=totals.kcal))
        else:
            lines.append(t("week.day", lang, day=label, kcal=totals.kcal, protein=totals.protein_g))
    lines.append("")
    if complete:
        lines.append(
            t(
                "week.average",
                lang,
                kcal=week.avg("kcal"),
                protein=week.avg("protein_g"),
                fat=week.avg("fat_g"),
                carbs=week.avg("carbs_g"),
                days=len(complete),
                logged=len(logged),
            )
        )
        if target is not None:
            diff = week.avg("kcal") - target.kcal
            key = "week.vs_target_over" if diff > 0 else "week.vs_target_under"
            lines.append(t(key, lang, target=target.kcal, diff=abs(diff)))
            lines.append(
                t("week.fiber_target", lang, fiber=week.avg("fiber_g"), target=target.fiber_g)
            )
        else:
            lines.append(t("week.fiber", lang, fiber=week.avg("fiber_g")))
    elif logged:
        lines.append(t("week.no_complete_days", lang, logged=len(logged)))
    if week.avg_score is not None:
        lines.append(t("week.score", lang, score=week.avg_score, junk=week.junk_meals))
    if week.workouts:
        lines.append(t("week.workouts", lang, count=week.workouts, kcal=week.burned_kcal))
    trend_line = format_trend(trend, lang)
    if trend_line:
        lines.append(trend_line)
    gap = week.photo_gap_pct
    if gap is not None and abs(gap) >= 10:
        key = "week.photo_gap_more" if gap > 0 else "week.photo_gap_less"
        lines.append(t(key, lang, pct=abs(gap), meals=week.checked_meals))
    elif gap is not None:
        lines.append(t("week.photo_gap_ok", lang, meals=week.checked_meals))
    return "\n".join(lines)


@dataclass(frozen=True)
class DigestRow:
    """One person's day in the evening digest."""

    name: str
    totals: DayTotals
    target: Targets | None


def format_digest(rows: list[DigestRow], day: date, lang: str) -> str:
    lines = [t("digest.header", lang, date=day.strftime("%d.%m")), ""]
    for r in rows:
        kcal, protein = r.totals.kcal, r.totals.protein_g
        parts = [
            t("digest.kcal_target", lang, kcal=kcal, target=r.target.kcal)
            if r.target
            else t("digest.kcal", lang, kcal=kcal),
            t("digest.protein_target", lang, protein=protein, target=r.target.protein_g)
            if r.target and r.target.protein_g
            else t("digest.protein", lang, protein=protein),
        ]
        lines.append(t("digest.row", lang, name=esc(r.name), numbers=" · ".join(parts)))
    return "\n".join(lines)


def format_top(standings: list[Standing], lang: str) -> str:
    if not standings:
        return t("top.nothing", lang)
    medals = ["🥇", "🥈", "🥉"]
    lines = [t("top.header", lang), ""]
    for i, s in enumerate(standings):
        lines.append(
            t(
                "top.row",
                lang,
                place=medals[i] if i < len(medals) else f"{i + 1}.",
                name=esc(s.name),
                complete=s.complete_days,
                protein="—" if s.protein_days is None else s.protein_days,
                score="—" if s.avg_score is None else s.avg_score,
                junk=s.junk_meals,
                workouts=s.workouts,
            )
        )
    return "\n".join([*lines, "", t("top.legend", lang)])


def fmt_kg(kg: float) -> str:
    return f"{kg:.1f}".rstrip("0").rstrip(".")


def fmt_signed(x: float) -> str:
    if round(x, 1) == 0:
        return "0"
    return f"{x:+.1f}".rstrip("0").rstrip(".").replace("-", "−")


def format_weight(
    change: WeightChange,
    prev_date: date | None,
    lang: str,
    trend: WeightTrend | None = None,
    replaced_kg: float | None = None,
) -> str:
    """``replaced_kg``: today's earlier weigh-in that this one replaced."""
    replaced = (
        [t("weight.replaced", lang, kg=fmt_kg(replaced_kg))] if replaced_kg is not None else []
    )
    if change.prev_kg is None or change.delta_prev is None or change.pct_prev is None:
        return "\n".join([t("weight.first", lang, kg=fmt_kg(change.kg)), *replaced])
    direction = "lost" if change.delta_prev < 0 else "gained" if change.delta_prev > 0 else "same"
    lines = [
        *replaced,
        t("weight.current", lang, kg=fmt_kg(change.kg)),
        t(
            f"weight.vs_prev_{direction}",
            lang,
            prev=fmt_kg(change.prev_kg),
            date=prev_date.strftime("%d.%m") if prev_date else "?",
            delta=fmt_signed(change.delta_prev),
            pct=fmt_signed(change.pct_prev),
        ),
    ]
    if change.first_kg is not None and change.delta_first is not None:
        lines.append(
            t(
                "weight.vs_first",
                lang,
                first=fmt_kg(change.first_kg),
                delta=fmt_signed(change.delta_first),
                pct=fmt_signed(change.pct_first or 0),
            )
        )
    trend_line = format_trend(trend, lang)
    if trend_line:
        lines.append(trend_line)
    return "\n".join(lines)


def format_profile(
    user: User | None,
    entries: list[WeightEntry],
    lang: str,
    target: Targets | None = None,
    trend: WeightTrend | None = None,
) -> str:
    empty = t("profile.empty_field", lang)
    weight = empty
    if entries:
        weight = t("profile.weight", lang, kg=fmt_kg(entries[-1].kg))
        if len(entries) > 1:
            delta = fmt_signed(entries[-1].kg - entries[0].kg)
            weight += " " + t("profile.weight_since_start", lang, delta=delta)
    text = t(
        "profile.text",
        lang,
        name=esc(user.first_name if user else ""),
        age=user.age if user and user.age else empty,
        sex=t(f"profile.sex_{user.sex}", lang) if user and user.sex else empty,
        height=t("profile.height", lang, cm=user.height_cm) if user and user.height_cm else empty,
        activity=esc(user.activity) if user and user.activity else empty,
        about=esc(user.about) if user and user.about else empty,
        weight=weight,
    )
    extra = [line for line in (format_trend(trend, lang),) if line]
    if user and user.timezone:
        extra.append(t("profile.timezone", lang, timezone=esc(user.timezone)))
    if target is not None:
        extra.append(
            t(
                "profile.target",
                lang,
                kcal=target.kcal,
                goal=t(f"profile.goal_{target.goal}", lang),
            )
        )
        if target.source == "observed":
            extra.append(t("profile.target_observed", lang, kcal=target.maintenance_kcal))
        if target.protein is not None:
            extra.append(
                t(
                    "profile.protein_target",
                    lang,
                    protein=target.protein.target_g,
                    min=target.protein.min_g,
                    max=target.protein.max_g,
                )
            )
        extra.append(t("profile.fiber_target", lang, fiber=target.fiber_g))
        if target.special_condition:
            extra.append(t("profile.special_note", lang))
    else:
        extra.append(t("today.no_target", lang))
    return text.rstrip("\n") + "\n" + "\n".join(extra)
