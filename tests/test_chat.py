from __future__ import annotations

import json
from datetime import datetime

from aiogram.types import Chat, Message, MessageEntity, User

from porciya_bot.analyzer import Analyzer, Prompts
from porciya_bot.chat import (
    BotIdentity,
    ChatResponder,
    is_reply_to_bot,
    mentions_bot,
    strip_mention,
)
from porciya_bot.db import repo
from porciya_bot.db.models import Activity
from porciya_bot.llm import LLMClient, ModelRouter
from porciya_bot.pipeline import MealPipeline
from porciya_bot.ratelimit import Quota

from .conftest import ROOT
from .fakes_anthropic import FakeClient, api_error, text_response
from .helpers import add_meal, add_user

ME = BotIdentity(id=999, username="PorciyaBot")
CHAT = Chat(id=-100, type="supergroup")
OLYA = User(id=7, is_bot=False, first_name="Оля")
PETRO = User(id=8, is_bot=False, first_name="Петро")
BOT = User(id=999, is_bot=True, first_name="Порція", username="PorciyaBot")


def msg(text: str, *, user: User = OLYA, reply_to: Message | None = None, mid: int = 50) -> Message:
    entities = []
    if "@" in text:
        start = text.index("@")
        end = start + len(text[start:].split()[0])
        entities.append(MessageEntity(type="mention", offset=start, length=end - start))
    return Message(
        message_id=mid,
        date=datetime(2026, 12, 3, 12, 0),
        chat=CHAT,
        from_user=user,
        text=text,
        entities=entities or None,
        reply_to_message=reply_to,
    )


def test_addressing_rules() -> None:
    bot_review = msg("Бургер, 3/10", user=BOT, mid=10)
    friend = msg("я поїв", user=PETRO, mid=11)
    assert is_reply_to_bot(msg("та ну", reply_to=bot_review), ME)
    assert not is_reply_to_bot(msg("та ну", reply_to=friend), ME)
    assert not is_reply_to_bot(msg("та ну"), ME)
    assert mentions_bot(msg("@porciyabot скільки білка в яйці?"), ME)
    assert not mentions_bot(msg("@petro привіт"), ME)
    assert not mentions_bot(msg("просто текст"), ME)
    assert strip_mention("@PorciyaBot скільки?", ME) == "скільки?"


def test_private_chat_is_always_addressed(db, settings) -> None:
    responder = ChatResponder(None, db, None, settings, Quota(db, per_hour=1), None, ME)  # type: ignore[arg-type]
    private = Message(
        message_id=1,
        date=datetime(2026, 12, 3),
        chat=Chat(id=7, type="private"),
        from_user=OLYA,
        text="привіт",
    )
    assert responder.addressed_to_me(private)
    assert not responder.addressed_to_me(msg("привіт"))


def make_responder(fake_bot, db, settings, responses, limit=20):
    client = FakeClient(responses)
    analyzer = Analyzer(LLMClient(client, ModelRouter(settings)), Prompts.load(ROOT / "prompts"))  # type: ignore[arg-type]
    pipeline = MealPipeline(fake_bot, db, analyzer, settings, Quota(db, per_hour=20))  # type: ignore[arg-type]
    responder = ChatResponder(
        fake_bot,  # type: ignore[arg-type]
        db,
        analyzer,
        settings,
        Quota(db, per_hour=limit),
        pipeline,
        ME,
    )
    return responder, client


async def test_reply_to_bot_gets_answer_with_context(db, settings, fake_bot) -> None:
    async with db.session() as s:
        await add_user(s, 7, name="Оля")
        u = await repo.get_user(s, 7)
        u.about = "хочу скинути 10 кг"
        await repo.add_weight(s, 7, 90.0)
        await s.commit()
    responder, client = make_responder(fake_bot, db, settings, [text_response("Ні, це 3/10.")])
    bot_review = msg("Бургер, <b>3/10</b>", user=BOT, mid=10)
    await responder.respond(msg("чого так мало?", reply_to=bot_review))

    assert fake_bot.sent[0]["text"] == "Ні, це 3/10."
    assert fake_bot.sent[0]["reply_parameters"].message_id == 50
    call = client.messages.calls[0]
    assert call["model"] == "claude-sonnet-5-5"
    assert "відповідь у чаті" in call["system"][0]["text"]
    prompt = call["messages"][0]["content"][0]["text"]
    assert "Бургер" in prompt and "чого так мало?" in prompt
    assert "хочу скинути 10 кг" in prompt and '"weight_kg": 90.0' in prompt


async def test_chat_knows_todays_meals_and_workouts(db, settings, fake_bot, monkeypatch) -> None:
    async with db.session() as s:
        for uid in (7, 8):
            await add_user(s, uid)
        lunch = await add_meal(s, 7, datetime(2026, 12, 3, 12, 15), 640, score=7)
        lunch.dish, lunch.protein_g, lunch.meal_type = "Борщ", 31, "main"
        late = await add_meal(s, 7, datetime(2026, 12, 3, 23, 20), 210)  # 00:20 local
        late.dish = "Сирок"
        (await add_meal(s, 7, datetime(2026, 12, 2, 12, 0))).dish = "Вчорашнє"
        (await add_meal(s, 8, datetime(2026, 12, 3, 12, 0))).dish = "Чуже"
        await repo.add_activity(
            s,
            Activity(
                user_id=7,
                chat_id=-100,
                message_id=1,
                done_at=datetime(2026, 12, 3, 17, 0),
                description="біг",
                minutes=30,
                kcal_burned=300,
            ),
        )
        await s.commit()
    monkeypatch.setattr("porciya_bot.chat.utcnow", lambda: datetime(2026, 12, 3, 23, 40))
    responder, client = make_responder(fake_bot, db, settings, [text_response("Борщ і сирок.")])
    await responder.respond(msg("@PorciyaBot що я сьогодні їв?"))
    prompt = client.messages.calls[0]["messages"][0]["content"][0]["text"]
    context = json.loads(prompt.split("Context (JSON):\n")[1].split("\n\nThe user's")[0])
    assert context["user_today_meals"][0] == {
        "time": "13:15",
        "dish": "Борщ",
        "kcal": 640,
        "protein_g": 31,
        "meal_type": "main",
        "health_score": 7,
    }
    assert [m["time"] for m in context["user_today_meals"]] == ["13:15", "00:20"]
    assert context["user_today_workouts"] == [
        {"time": "18:00", "description": "біг", "minutes": 30, "kcal_burned": 300}
    ]


async def test_mention_includes_quoted_friend_message(db, settings, fake_bot) -> None:
    responder, client = make_responder(fake_bot, db, settings, [text_response("Петро бреше.")])
    friend = msg("я за день з'їв 1000 ккал", user=PETRO, mid=11)
    await responder.respond(msg("@PorciyaBot це правда?", reply_to=friend))
    prompt = client.messages.calls[0]["messages"][0]["content"][0]["text"]
    assert "Петро" in prompt and "1000 ккал" in prompt and "це правда?" in prompt
    assert "@PorciyaBot" not in prompt.split("<message>")[1]


async def test_chat_api_error_and_rate_limit(db, settings, fake_bot) -> None:
    responder, _ = make_responder(fake_bot, db, settings, [api_error()], limit=1)
    await responder.respond(msg("@PorciyaBot привіт"))
    await responder.respond(msg("@PorciyaBot привіт"))
    assert "недоступний" in fake_bot.sent[0]["text"]
    assert "⏳" in fake_bot.sent[1]["text"]
