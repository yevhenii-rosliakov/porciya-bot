"""Logging for yesterday: a description or caption that starts with "вчора" ("yesterday"),
optionally followed by the time, e.g. "вчора 19:30 борщ"."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import time

from . import i18n

# Without a time in the text.
DEFAULT_TIME = time(12)
_SEPARATORS = r"[\s,.:;–—-]*"


def _words() -> set[str]:
    """The words from every locale: people mix languages, whatever their /lang."""
    return {w for lang in i18n.available_languages() for w in i18n.variants("backdate.words", lang)}


def _split(text: str) -> tuple[time, str] | None:
    """The time and the rest of the text, or None if it isn't about yesterday."""
    words = "|".join(re.escape(w) for w in sorted(_words()))
    m = re.match(
        rf"\s*(?:{words})\b{_SEPARATORS}"
        rf"(?:([01]?\d|2[0-3]):([0-5]\d)(?!\d){_SEPARATORS})?(.*)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if m is None:
        return None
    hour, minute, rest = m.groups()
    return (time(int(hour), int(minute)) if hour else DEFAULT_TIME), rest.strip()


def split_backdate(captions: Iterable[str]) -> tuple[time | None, str]:
    """The time yesterday a meal is logged for (None: it's for now) and its caption without
    that prefix. ``captions`` are the captions of the meal's photos, or its description."""
    at: time | None = None
    rest = []
    for caption in captions:
        found = _split(caption) if at is None else None
        if found is not None:
            at, caption = found
        if caption:
            rest.append(caption)
    return at, "\n".join(rest)
