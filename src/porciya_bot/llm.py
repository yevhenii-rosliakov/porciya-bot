"""Per-task model routing and the single place the Claude API is called.

Code elsewhere names a ``Task``; ``ModelRouter.get_model(task)`` resolves it to the model
configured for that task (MODEL_* settings), so no model ID is hardcoded outside config.
Every call is logged with its task, model, token usage and latency, so cost per task and per
model can be compared from the logs, and stored per user for the admin reports (usage.py).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import anthropic

from .config import Settings
from .usage import UsageRecorder, attempts

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Classification and extraction answer with a small JSON object; this cap leaves room for
# the (low-effort) thinking that counts toward max_tokens.
SMALL_MAX_TOKENS = 2048


class Task(StrEnum):
    CLASSIFY = "classify"
    EXTRACT = "extract"
    # Second extraction attempt after an invalid or low-confidence first one.
    EXTRACT_FALLBACK = "extract_fallback"
    REVIEW = "review"
    SUMMARY = "summary"
    ACTIVITY = "activity"
    REPLY = "reply"
    # A reply to a meal's review that may correct it ("it was half a portion").
    CORRECT = "correct"
    # Activity factors and weight goal read off the free-text /activity and /about.
    PROFILE = "profile"


@dataclass(frozen=True)
class Route:
    model: str
    max_tokens: int
    effort: str | None


def supports_server_fallback(model: str) -> bool:
    # Haiku has no server-side refusal fallback; the parameter would be rejected.
    return not model.startswith("claude-haiku")


class ModelRouter:
    def __init__(self, settings: Settings) -> None:
        self._models = {
            Task.CLASSIFY: settings.model_classify,
            Task.EXTRACT: settings.model_extract,
            Task.EXTRACT_FALLBACK: settings.model_extract_fallback,
            Task.REVIEW: settings.model_review,
            Task.SUMMARY: settings.model_summary,
            Task.ACTIVITY: settings.model_activity,
            Task.REPLY: settings.model_reply,
            Task.CORRECT: settings.model_correct,
            Task.PROFILE: settings.model_profile,
        }
        self._max_tokens = settings.max_tokens
        self._effort = settings.anthropic_effort
        self.use_fallbacks = settings.anthropic_fallbacks

    def get_model(self, task: Task) -> str:
        return self._models[task]

    def route(self, task: Task) -> Route:
        if task in (Task.CLASSIFY, Task.EXTRACT, Task.EXTRACT_FALLBACK, Task.PROFILE):
            return Route(self.get_model(task), SMALL_MAX_TOKENS, "low")
        return Route(self.get_model(task), self._max_tokens, self._effort)


@dataclass
class LLMResponse:
    text: str
    stop_reason: str | None
    model: str

    @property
    def refused(self) -> bool:
        return self.stop_reason == "refusal"


class LLMError(Exception):
    """The API could not be reached / kept failing after the SDK's retries."""


class LLMClient:
    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        router: ModelRouter,
        recorder: UsageRecorder | None = None,
    ) -> None:
        self._client = client
        self.router = router
        self._recorder = recorder

    async def call(
        self,
        task: Task,
        *,
        system: str,
        content: list[dict[str, Any]],
        schema: dict[str, Any] | None = None,
    ) -> LLMResponse:
        route = self.router.route(task)
        output_config: dict[str, Any] = {}
        if route.effort:
            output_config["effort"] = route.effort
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        kwargs: dict[str, Any] = {
            "model": route.model,
            "max_tokens": route.max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": content}],
        }
        if output_config:
            kwargs["output_config"] = output_config
        if self.router.use_fallbacks and supports_server_fallback(route.model):
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"

        started = time.monotonic()
        try:
            response = await self._client.beta.messages.create(**kwargs)
        except (anthropic.APIConnectionError, anthropic.RateLimitError) as e:
            await self._failed(task, route.model, started, type(e).__name__)
            raise LLMError(type(e).__name__) from e
        except anthropic.APIStatusError as e:
            await self._failed(task, route.model, started, f"{type(e).__name__} {e.status_code}")
            raise LLMError(f"{type(e).__name__} {e.status_code}") from e

        usage = getattr(response, "usage", None)
        # The model that actually answered (differs from route.model after a fallback).
        served_by = getattr(response, "model", None) or route.model
        stop_reason = getattr(response, "stop_reason", None)
        log.info(
            "claude call",
            extra={
                "task": str(task),
                "model": route.model,
                "served_by": served_by,
                "latency_ms": round((time.monotonic() - started) * 1000),
                "stop_reason": stop_reason,
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None),
                "cache_read_tokens": getattr(usage, "cache_read_input_tokens", None),
                "cache_write_tokens": getattr(usage, "cache_creation_input_tokens", None),
            },
        )
        if self._recorder is not None:
            await self._recorder.record(
                str(task), attempts(usage, requested=route.model, served_by=served_by)
            )
        texts = [
            getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text"
        ]
        # With a schema only the last block is the answer: since Sonnet 5.6 an earlier one can
        # hold unfinished JSON.
        text = "".join(texts if schema is None else texts[-1:]).strip()
        return LLMResponse(text=text, stop_reason=stop_reason, model=served_by)

    async def _failed(self, task: Task, model: str, started: float, err: str) -> None:
        log.warning(
            "claude call failed",
            extra={
                "task": str(task),
                "model": model,
                "latency_ms": round((time.monotonic() - started) * 1000),
                "err": err,
            },
        )
        if self._recorder is not None:
            await self._recorder.record_failure(str(task), model, err)
