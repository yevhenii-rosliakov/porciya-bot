"""Render daily totals into localized chat messages."""

from __future__ import annotations

import html

from .db.stats import DayTotals
from .i18n import t


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def format_today(name: str, totals: DayTotals, lang: str) -> str:
    if totals.source == "none":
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
    if totals.source == "summary":
        lines.append(t("today.source_summary", lang))
    return "\n".join(lines)
