from __future__ import annotations

import json
from types import SimpleNamespace

import anthropic
import httpx2


def text_response(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=10, output_tokens=10, cache_read_input_tokens=0),
    )


def analysis_json(**overrides) -> str:
    data = {
        "kind": "meal",
        "dish": "Бургер",
        "kcal": 850,
        "protein_g": 35,
        "fat_g": 45,
        "carbs_g": 70,
        "macros_source": "estimate",
        "health_score": 3,
        "is_junk": True,
        "portion_vs_logged": "unknown",
        "reply_text": "О, фея похудея прилетіла 🧚",
        "joke": "фея похудея",
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def api_error(status: int = 529) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, request=request, json={"error": {"message": "overloaded"}})
    return anthropic.APIStatusError("overloaded", response=response, body=None)


class FakeMessages:
    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClient:
    def __init__(self, responses: list) -> None:
        self.messages = FakeMessages(responses)
        self.beta = SimpleNamespace(messages=self.messages)
