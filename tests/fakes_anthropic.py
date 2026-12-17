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


def classify_json(*roles: str) -> str:
    return json.dumps({"images": [{"index": i, "role": r} for i, r in enumerate(roles)]})


def extract_json(kcal: int = 650, confidence: float = 0.95, **overrides) -> str:
    data = {
        "kcal": kcal,
        "protein_g": 40,
        "fat_g": 20,
        "carbs_g": 70,
        "alcohol_g": 0,
        "fiber_g": 0,
        "burned_kcal": 0,
        "weight_g": 0,
        "macros_shown": True,
        "confidence": confidence,
    }
    data.update(overrides)
    return json.dumps(data)


def activity_extract_json(kcal_burned: int = 420, confidence: float = 0.95, **overrides) -> str:
    data = {
        "description": "силове тренування",
        "minutes": 60,
        "kcal_burned": kcal_burned,
        "confidence": confidence,
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def activity_json(**overrides) -> str:
    data = {"reply_text": "Залізо тягав, а не телефон 💪", "joke": "залізо"}
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def review_json(**overrides) -> str:
    data = {
        "dish": "Бургер",
        "items": [
            {"name": "булка", "grams": 90, "kcal": 240},
            {"name": "котлета", "grams": 150, "kcal": 400},
            {"name": "соус і сир", "grams": 50, "kcal": 210},
        ],
        "estimated_kcal": 850,
        "macros_from": "photo",
        "kcal": 850,
        "protein_g": 35,
        "fat_g": 45,
        "carbs_g": 70,
        "alcohol_g": 0,
        "fiber_g": 3,
        "meal_type": "main",
        "health_score": 3,
        "is_junk": True,
        "portion_vs_logged": "unknown",
        "screenshot_matches_photo": "no_screenshot",
        "same_meal_as_previous": False,
        "reply_text": "О, фея похудея прилетіла 🧚",
        "joke": "фея похудея",
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def day_json(**overrides) -> str:
    data = {"health_score": 4, "reply_text": "День так собі, 4/10", "joke": "так собі"}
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
