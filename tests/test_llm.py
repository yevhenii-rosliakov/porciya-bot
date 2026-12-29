from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from porciya_bot.llm import LLMClient, LLMError, ModelRouter, Task

from .conftest import make_settings
from .fakes_anthropic import FakeClient, api_error, text_response


def test_router_defaults_and_overrides(tmp_path) -> None:
    router = ModelRouter(make_settings(tmp_path))
    assert {t: router.get_model(t) for t in Task} == {
        Task.CLASSIFY: "claude-haiku-5-5",
        Task.EXTRACT: "claude-haiku-5-5",
        Task.EXTRACT_FALLBACK: "claude-sonnet-5-6",
        Task.REVIEW: "claude-sonnet-5-6",
        Task.SUMMARY: "claude-sonnet-5-6",
        Task.ACTIVITY: "claude-sonnet-5-6",
        Task.REPLY: "claude-sonnet-5-6",
        Task.CORRECT: "claude-sonnet-5-6",
        Task.PROFILE: "claude-haiku-5-5",
    }
    assert router.route(Task.PROFILE).effort == "low"
    custom = ModelRouter(make_settings(tmp_path, model_reply="claude-haiku-5-5"))
    assert custom.get_model(Task.REPLY) == "claude-haiku-5-5"
    assert custom.route(Task.EXTRACT).effort == "low"


async def test_call_logs_task_model_tokens_latency(settings, caplog) -> None:
    client = FakeClient([text_response("hi")])
    llm = LLMClient(client, ModelRouter(settings))  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO, logger="porciya_bot.llm"):
        response = await llm.call(Task.REPLY, system="s", content=[{"type": "text", "text": "x"}])
    assert response.text == "hi"
    rec = next(r for r in caplog.records if r.getMessage() == "claude call")
    assert (rec.task, rec.model, rec.input_tokens, rec.output_tokens) == (
        "reply",
        "claude-sonnet-5-6",
        10,
        10,
    )
    assert isinstance(rec.latency_ms, int)


async def test_structured_answer_is_the_last_text_block(settings) -> None:
    def two_blocks():
        response = text_response('{"a": 1}')
        response.content.insert(1, SimpleNamespace(type="text", text='{"a": '))
        return response

    llm = LLMClient(FakeClient([two_blocks(), two_blocks()]), ModelRouter(settings))  # type: ignore[arg-type]
    structured = await llm.call(Task.REVIEW, system="s", content=[], schema={"type": "object"})
    assert structured.text == '{"a": 1}'
    plain = await llm.call(Task.REPLY, system="s", content=[])
    assert plain.text == '{"a": {"a": 1}'  # free text keeps every block


async def test_fallbacks_only_for_models_that_support_them(tmp_path) -> None:
    client = FakeClient([text_response("a"), text_response("b")])
    llm = LLMClient(client, ModelRouter(make_settings(tmp_path)))  # type: ignore[arg-type]
    await llm.call(Task.REVIEW, system="s", content=[])
    await llm.call(Task.CLASSIFY, system="s", content=[])
    review, classify = client.messages.calls
    assert review["fallbacks"] == "default" and review["betas"]
    assert "fallbacks" not in classify and "betas" not in classify
    off = FakeClient([text_response("a")])
    llm_off = LLMClient(off, ModelRouter(make_settings(tmp_path, anthropic_fallbacks=False)))  # type: ignore[arg-type]
    await llm_off.call(Task.REVIEW, system="s", content=[])
    assert "fallbacks" not in off.messages.calls[0]


async def test_api_error_is_logged_and_raised(settings, caplog) -> None:
    llm = LLMClient(FakeClient([api_error(500)]), ModelRouter(settings))  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="porciya_bot.llm"), pytest.raises(LLMError):
        await llm.call(Task.SUMMARY, system="s", content=[])
    rec = next(r for r in caplog.records if r.getMessage() == "claude call failed")
    assert (rec.task, rec.model) == ("summary", "claude-sonnet-5-6")
