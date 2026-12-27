"""Keep each user's activity factors, weight goal and special condition (pregnancy,
breastfeeding, a medical condition) in step with their /activity and /about texts. Claude
reads them once per change, so the daily target is a stable number the bot computes itself
(the same in /today and in every review)."""

from __future__ import annotations

import logging

from sqlalchemy import or_, select

from .analyzer import Analyzer, AnalyzerError
from .db.models import User
from .db.repo import Database
from .profile import snap_factor
from .usage import attributed_to

log = logging.getLogger(__name__)


async def refresh_factors(user: User, analyzer: Analyzer) -> None:
    """Re-read the factors from the user's texts (in place; the caller commits).

    Both texts empty → factors cleared (defaults apply). On an API or output failure the
    old values are kept."""
    if not user.activity and not user.about:
        user.activity_factor_work = user.activity_factor_total = None
        user.goal = user.special_condition = None
        return
    try:
        with attributed_to(user.id, user.chat_id, user.first_name, user.username):
            factors = await analyzer.read_profile(user.activity or "", user.about or "")
    except AnalyzerError as e:
        log.warning("profile factors failed", extra={"err": str(e)})
        return
    if factors is None:
        return
    work = snap_factor(factors.activity_factor_work)
    total = snap_factor(factors.activity_factor_total)
    if work is not None and total is not None and total < work:
        total = work
    user.activity_factor_work, user.activity_factor_total = work, total
    user.goal = factors.goal
    user.special_condition = factors.special_condition


async def backfill_factors(db: Database, analyzer: Analyzer) -> int:
    """Users who filled in /activity or /about before factors existed, or before the
    special condition was read (NULL, once: afterwards it's "none" or a condition).
    Returns how many were updated."""
    async with db.session() as session:
        users = list(
            (
                await session.execute(
                    select(User).where(
                        or_(
                            User.activity_factor_total.is_(None),
                            User.special_condition.is_(None),
                        ),
                        or_(User.activity.is_not(None), User.about.is_not(None)),
                    )
                )
            ).scalars()
        )
        for user in users:
            await refresh_factors(user, analyzer)
        await session.commit()
    return len(users)
