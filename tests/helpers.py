from __future__ import annotations

from datetime import datetime

from porciya_bot.db import repo
from porciya_bot.db.models import Meal


async def add_user(session, uid: int, chat_id: int = -100, name: str = "", goal: int | None = None):
    user = await repo.upsert_user(
        session,
        user_id=uid,
        chat_id=chat_id,
        first_name=name or f"U{uid}",
        username=None,
        roast_default="spicy",
    )
    user.daily_kcal_goal = goal
    return user


async def add_meal(
    session,
    uid: int,
    eaten_at_utc: datetime,
    kcal: int = 500,
    *,
    chat_id: int = -100,
    junk: bool = False,
    score: int = 5,
    message_id: int = 1,
) -> Meal:
    return await repo.add_meal(
        session,
        Meal(
            user_id=uid,
            chat_id=chat_id,
            message_id=message_id,
            source_message_ids=str(message_id),
            eaten_at=eaten_at_utc,
            dish="x",
            kcal=kcal,
            protein_g=10,
            fat_g=10,
            carbs_g=10,
            macros_source="estimate",
            health_score=score,
            is_junk=junk,
            kind="meal",
        ),
    )
