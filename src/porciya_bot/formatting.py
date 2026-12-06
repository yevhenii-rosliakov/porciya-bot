"""Render daily totals into localized chat messages."""

from __future__ import annotations

import html
from datetime import date

from .db.models import User, WeightEntry
from .db.stats import DayTotals
from .i18n import t
from .profile import WeightChange


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def format_today(name: str, totals: DayTotals, lang: str) -> str:
    if totals.source == "none" and not totals.burned_kcal:
        return t("today.nothing", lang)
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
    if totals.burned_kcal:
        lines.append(
            t("today.burned", lang, kcal=totals.burned_kcal, net=totals.kcal - totals.burned_kcal)
        )
    if totals.source == "summary":
        lines.append(t("today.source_summary", lang))
    return "\n".join(lines)


def fmt_kg(kg: float) -> str:
    return f"{kg:.1f}".rstrip("0").rstrip(".")


def fmt_signed(x: float) -> str:
    if round(x, 1) == 0:
        return "0"
    return f"{x:+.1f}".rstrip("0").rstrip(".").replace("-", "−")


def format_weight(change: WeightChange, prev_date: date | None, lang: str) -> str:
    if change.prev_kg is None or change.delta_prev is None or change.pct_prev is None:
        return t("weight.first", lang, kg=fmt_kg(change.kg))
    trend = "lost" if change.delta_prev < 0 else "gained" if change.delta_prev > 0 else "same"
    lines = [
        t("weight.current", lang, kg=fmt_kg(change.kg)),
        t(
            f"weight.vs_prev_{trend}",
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
    return "\n".join(lines)


def format_profile(user: User | None, entries: list[WeightEntry], lang: str) -> str:
    empty = t("profile.empty_field", lang)
    weight = empty
    if entries:
        weight = t("profile.weight", lang, kg=fmt_kg(entries[-1].kg))
        if len(entries) > 1:
            delta = fmt_signed(entries[-1].kg - entries[0].kg)
            weight += " " + t("profile.weight_since_start", lang, delta=delta)
    return t(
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
