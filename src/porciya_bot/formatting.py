"""Render stats objects into localized chat messages."""

from __future__ import annotations

import html

from .db.stats import DayTotals, Leaderboards, LeaderEntry, UserStats
from .i18n import t, variants


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{esc(name) or user_id}</a>'


def format_today(name: str, totals: DayTotals, goal: int | None, lang: str) -> str:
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
    if goal:
        if totals.kcal > goal:
            lines.append(t("today.goal_over", lang, goal=goal, over=totals.kcal - goal))
        else:
            lines.append(t("today.goal_left", lang, goal=goal, left=goal - totals.kcal))
    else:
        lines.append(t("today.no_goal", lang))
    return "\n".join(lines)


def format_stats(name: str, s: UserStats, lang: str) -> str:
    period = t(f"period.{s.period}", lang)
    if s.days_logged == 0 and s.meals == 0:
        return t("stats.nothing", lang, period=period)
    lines = [
        t("stats.header", lang, name=esc(name), period=period),
        t("stats.days", lang, logged=s.days_logged, days=s.days),
        t(
            "stats.avg",
            lang,
            kcal=s.avg_kcal,
            protein=s.avg_protein_g,
            fat=s.avg_fat_g,
            carbs=s.avg_carbs_g,
        ),
        t("stats.meals", lang, meals=s.meals, junk=s.junk_meals),
    ]
    if s.avg_health is not None:
        lines.append(t("stats.health", lang, score=s.avg_health))
    if s.goal:
        lines.append(t("stats.over_goal", lang, goal=s.goal, count=s.days_over_goal))
    lines.append(t("stats.streak", lang, current=s.current_streak, best=s.best_streak))
    return "\n".join(lines)


def _board(title_key: str, entries: list[LeaderEntry], lang: str) -> list[str]:
    medals = variants("top.medals", lang) or ["1.", "2.", "3."]
    lines = [t(title_key, lang)]
    if not entries:
        lines.append(t("top.empty_board", lang))
    for i, e in enumerate(entries):
        value = int(e.value) if float(e.value).is_integer() else e.value
        medal = medals[i] if i < len(medals) else f"{i + 1}."
        lines.append(t("top.entry", lang, medal=medal, name=esc(e.name), value=value))
    return lines


def format_top(boards: Leaderboards, lang: str) -> str:
    period = t(f"period.{boards.period}", lang)
    if boards.empty:
        return t("top.nothing", lang, period=period)
    lines = [t("top.header", lang, period=period), ""]
    for key, entries in (
        ("top.most_meals", boards.most_meals),
        ("top.healthiest", boards.healthiest),
        ("top.junk_king", boards.junk_king),
        ("top.over_goal", boards.over_goal),
    ):
        lines += [*_board(key, entries, lang), ""]
    return "\n".join(lines).rstrip()
