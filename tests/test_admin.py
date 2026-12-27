"""Usage per person, and the admin reports over it."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.filters import CommandObject
from aiogram.types import Chat, Message, User
from sqlalchemy import select

from porciya_bot import admin
from porciya_bot.access import AllowlistMiddleware
from porciya_bot.analyzer import Analyzer, Prompts
from porciya_bot.db import repo
from porciya_bot.db.models import NO_USER, LLMCall, utcnow
from porciya_bot.handlers.admin import build_router
from porciya_bot.llm import LLMClient, LLMError, ModelRouter, Task
from porciya_bot.pricing import cost_usd
from porciya_bot.usage import UsageRecorder, attributed_to

from .conftest import ROOT, make_settings
from .fakes_anthropic import FakeClient, api_error, classify_json, review_json, text_response
from .helpers import add_user
from .test_chat import PETRO, make_responder, msg
from .test_group import Harness
from .test_pipeline import make_pipeline, meal
from .test_tracking_fixes import Commands

NOW = datetime(2026, 12, 12, 19, 0)  # 20:00 in Warsaw


def call(uid: int, at: datetime = NOW, **kw) -> LLMCall:
    values = {"task": "review", "model": "claude-sonnet-5-5", "cost_usd": 0.05}
    return LLMCall(user_id=uid, chat_id=-100, created_at=at, **(values | kw))


async def stored(db) -> list[LLMCall]:
    async with db.session() as s:
        return list((await s.execute(select(LLMCall).order_by(LLMCall.id))).scalars())


def client_for(db, settings, *responses) -> LLMClient:
    return LLMClient(FakeClient(list(responses)), ModelRouter(settings), UsageRecorder(db))  # type: ignore[arg-type]


# --- cost ----------------------------------------------------------------------------------


def test_cost() -> None:
    m = 1_000_000
    none = {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0}
    sonnet = cost_usd(
        "claude-sonnet-5-5", input_tokens=m, output_tokens=m, cache_read=m, cache_write=m
    )
    assert sonnet == pytest.approx(2 + 10 + 0.10 + 2.50)
    haiku = "claude-haiku-5-5"
    assert cost_usd(haiku, **none | {"input_tokens": 1000, "output_tokens": 1000}) == (
        pytest.approx(0.0006)
    )
    # A prompt over 100k tokens, the cached part included, costs more.
    long = none | {"input_tokens": 1000, "cache_read": 100_000, "output_tokens": 1000}
    assert cost_usd(haiku, **long) == pytest.approx(0.0005 + 0.005 + 0.0025)
    assert cost_usd("claude-haiku-4-5-20251001", **none | {"output_tokens": m}) == 5
    assert cost_usd("claude-opus-5-9", **none) is None
    assert cost_usd(haiku, **none | {"input_tokens": 500}) == 0  # declined before any output


def test_configured_models_have_prices(tmp_path) -> None:
    router = ModelRouter(make_settings(tmp_path))
    for task in Task:
        model = router.get_model(task)
        assert (
            cost_usd(model, input_tokens=1, output_tokens=1, cache_read=0, cache_write=0)
            is not None
        )


# --- recording -----------------------------------------------------------------------------


async def test_calls_are_stored_for_the_person_who_caused_them(db, settings) -> None:
    llm = client_for(db, settings, text_response("a"), text_response("b"), api_error(529))
    with attributed_to(7, -100, "О\nля", "olya"):
        await llm.call(Task.REPLY, system="s", content=[])
    await llm.call(Task.REPLY, system="s", content=[])
    with attributed_to(7, -100), pytest.raises(LLMError):
        await llm.call(Task.REVIEW, system="s", content=[])
    ok, nobody, failed = await stored(db)
    assert (ok.user_id, ok.chat_id, ok.task, ok.model) == (7, -100, "reply", "claude-sonnet-5-5")
    assert (ok.input_tokens, ok.output_tokens, ok.error) == (10, 10, None)
    assert ok.cost_usd == pytest.approx(0.00012)
    assert ok.user_name == "О ля @olya"
    assert (nobody.user_id, nobody.user_name, nobody.chat_id) == (NO_USER, None, None)
    assert (failed.user_id, failed.cost_usd, failed.output_tokens) == (7, 0, 0)
    assert failed.error is not None and "529" in failed.error


async def test_meals_chat_and_recap_are_attributed(db, settings, fake_bot) -> None:
    pipeline, _ = make_pipeline(
        fake_bot,
        db,
        settings,
        [text_response(classify_json("food_photo")), text_response(review_json())],
    )
    pipeline.analyzer.llm._recorder = UsageRecorder(db)
    await pipeline.process(meal(1))
    responder, _ = make_responder(fake_bot, db, settings, [text_response("ні")])
    responder.analyzer.llm._recorder = UsageRecorder(db)
    await responder.respond(msg("@PorciyaBot привіт", user=PETRO))
    scheduler = Harness(db, settings, ["комент"]).scheduler
    scheduler.analyzer.llm._recorder = UsageRecorder(db)
    assert await scheduler._comment(-200, [], "uk") == "комент"
    assert [(r.user_id, r.chat_id, r.task) for r in await stored(db)] == [
        (7, -100, "classify"),
        (7, -100, "review"),
        (PETRO.id, -100, "reply"),
        (NO_USER, -200, "reply"),
    ]
    names = [r.user_name for r in await stored(db)]
    assert all(names[:3]) and names[3] is None


async def test_a_fallback_stores_both_attempts(db, settings) -> None:
    response = text_response("a")
    response.model = "claude-opus-4-8"

    def part(kind: str, model: str, out: int) -> SimpleNamespace:
        return SimpleNamespace(
            type=kind,
            model=model,
            input_tokens=100,
            output_tokens=out,
            cache_read_input_tokens=5,
            cache_creation_input_tokens=6,
        )

    response.usage.iterations = [
        part("message", "claude-sonnet-5-5", 3),
        part("fallback_message", "claude-opus-4-8", 20),
    ]
    await client_for(db, settings, response).call(Task.REVIEW, system="s", content=[])
    rows = await stored(db)
    assert [(r.model, r.output_tokens) for r in rows] == [
        ("claude-sonnet-5-5", 3),
        ("claude-opus-4-8", 20),
    ]
    assert (rows[0].cache_read_tokens, rows[0].cache_write_tokens) == (5, 6)


async def test_an_answer_survives_a_failure_to_store_its_usage(db, settings) -> None:
    llm = client_for(db, settings, text_response("hi"))
    async with db.engine.begin() as conn:
        await conn.run_sync(LLMCall.__table__.drop)
    assert (await llm.call(Task.REPLY, system="s", content=[])).text == "hi"


async def test_profile_call_of_a_new_user_is_stored(db, settings) -> None:
    """/about inserts the user first; that write must not lock out the usage row."""
    reply = '{"activity_factor_work": 1.2, "activity_factor_total": 1.2, "goal": "lose"}'
    llm = client_for(db, settings, text_response(reply))
    commands = Commands(settings, db, analyzer=Analyzer(llm, Prompts.load(ROOT / "prompts")))
    await commands.run("about", "хочу схуднути", uid=7)
    (row,) = await stored(db)
    assert (row.user_id, row.task) == (7, "profile")
    async with db.session() as s:
        assert (await repo.get_user(s, 7)).goal == "lose"


async def test_forgetme_keeps_who_the_cost_was_for(db, settings) -> None:
    async with db.session() as s:
        await add_user(s, 1)
        s.add_all([call(1, utcnow(), user_name="Old"), call(1, utcnow(), user_name="Оля @olya")])
        assert await repo.forget_user(s, 1)
        await s.commit()
        assert await repo.get_user(s, 1) is None
    report = await admin.build_report(db, settings, "users")
    assert "1 Оля @olya" in report.splitlines() and "$0.10" in report and "Old" not in report


# --- reports -------------------------------------------------------------------------------


@pytest.fixture
async def usage(db, monkeypatch):
    monkeypatch.setattr("porciya_bot.admin.utcnow", lambda: NOW)
    async with db.session() as s:
        s.add_all(
            [
                call(
                    1,
                    user_name="Оля <3",
                    input_tokens=1000,
                    cache_read_tokens=500,
                    output_tokens=200,
                ),
                call(1, NOW - timedelta(days=1), task="reply", input_tokens=500),
                call(
                    2,
                    user_name="Петро @petro_the_great",
                    input_tokens=2_000_000,
                    output_tokens=10,
                    cost_usd=4.0,
                ),
                call(2, cost_usd=0.0, error="APIStatusError 529"),
                call(55, model="claude-new-9", cost_usd=None),
                call(NO_USER, cost_usd=0.001),
                # 23:30 on Dec 5 in Warsaw: the eighth day back.
                call(1, datetime(2026, 12, 5, 22, 30), cost_usd=9.0),
            ]
        )
        await s.commit()
    return db


def rows_of(report: str) -> dict[str, list[str]]:
    return {line.split()[0]: line.split()[1:] for line in report.splitlines() if line.strip()}


async def test_users_report(usage, settings) -> None:
    text = await admin.build_report(usage, settings, "users", 7)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    assert lines[0] == "Usage per person, last 7 days"
    assert lines[3:8] == [
        "Петро @petro 1 2.00M 10 $4.00",
        "Оля <3 2 2.0k 200 $0.10",
        "(no user) 1 0 0 <$0.01",
        "55 1 0 0 $0.00",
        "total 5 2.00M 210 $4.10",
    ]
    assert lines[9:13] == ["Telegram IDs", "2 Петро @petro_the_great", "1 Оля <3", "55"]
    assert "claude-new-9 (1 calls)" in text
    assert "$9.10" in await admin.build_report(usage, settings, "users", 8)


async def test_other_reports(usage, settings) -> None:
    summary = await admin.build_report(usage, settings, "summary")
    assert rows_of(summary)["today"] == ["3", "4", "1", "$4.05"]
    assert "Analyses today: 0 of 500" in summary and "Counting since 2026-12-05" in summary
    days = rows_of(await admin.build_report(usage, settings, "days", 7))
    assert days["2026-12-12"][0] == "4" and days["2026-12-11"] == ["1", "500", "0", "$0.05"]
    tasks = await admin.build_report(usage, settings, "tasks", 7)
    assert "claude-sonnet-5-5\n" in tasks and rows_of(tasks)["reply"][0] == "1"
    errors = await admin.build_report(usage, settings, "errors", 7)
    assert "1x review: APIStatusError 529 (last 12-12 20:00)" in errors


@pytest.mark.parametrize("name", list(admin.REPORTS))
async def test_reports_without_any_calls(db, settings, name) -> None:
    assert await admin.build_report(db, settings, name)


# --- /admin --------------------------------------------------------------------------------


async def ask(db, settings, args: str | None, *, uid: int = 42, chat: str = "private") -> list[str]:
    handler = build_router(settings, db).message.handlers[0].callback
    answers: list[str] = []

    async def answer(text: str) -> None:
        answers.append(text)

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=uid),
        chat=SimpleNamespace(type=chat),
        reply=answer,
        answer=answer,
    )
    await handler(message, CommandObject(command="admin", args=args))
    return answers


async def test_admin_command(usage, tmp_path) -> None:
    s = make_settings(tmp_path, admin_user_ids="42, 43")
    assert s.admin_user_ids == [42, 43]
    (users,) = await ask(usage, s, "users 30")
    assert users.startswith("<pre>Usage per person, last 30 days") and "Оля &lt;3" in users
    assert "Claude usage" in (await ask(usage, s, None))[0]
    for bad in ("nope", "users x", "users 0", "users 7 8"):
        assert "/admin users:" in (await ask(usage, s, bad))[0]
    (group,) = await ask(usage, s, "users", chat="supergroup")
    assert "private" in group and "Петро" not in group
    assert await ask(usage, s, "users", uid=7) == []
    assert await ask(usage, make_settings(tmp_path), "users") == []


async def test_admin_gets_through_the_allowlist_in_private_only(tmp_path) -> None:
    middleware = AllowlistMiddleware(make_settings(tmp_path, admin_user_ids="42"))

    async def passes(uid: int, text: str, chat_type: str = "private") -> bool:
        async def handler(event, data) -> bool:
            return True

        message = Message(
            message_id=1,
            date=utcnow(),
            chat=Chat(id=uid if chat_type == "private" else -999, type=chat_type),
            from_user=User(id=uid, is_bot=False, first_name="x"),
            text=text,
        )
        return bool(await middleware(handler, message, {}))

    assert await passes(42, "/admin users 30")
    assert not await passes(42, "hello")
    assert not await passes(7, "/admin")
    assert not await passes(42, "/admin", "supergroup")


# --- porciya-admin -------------------------------------------------------------------------


def test_command_line(tmp_path, monkeypatch, capsys) -> None:
    from porciya_bot.migrate import upgrade_to_head

    path = tmp_path / "cli.db"
    monkeypatch.chdir(tmp_path)  # no .env here
    for name, value in (
        ("TELEGRAM_BOT_TOKEN", "x"),
        ("ANTHROPIC_API_KEY", "x"),
        ("DB_PATH", str(path)),
    ):
        monkeypatch.setenv(name, value)
    assert admin.main([]) == 1 and not path.exists()
    upgrade_to_head(ROOT / "migrations", f"sqlite:///{path}")
    capsys.readouterr()
    assert admin.main(["users", "--days", "30"]) == 0
    assert "Usage per person, last 30 days" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        admin.main(["users", "--days", "0"])
