"""Split a Telegram HTML message that is over the length limit into several valid ones."""

from __future__ import annotations

import html
import re
from collections.abc import Iterator

# Telegram counts UTF-16 units of the text without its tags, entities as one character.
MAX_MESSAGE_CHARS = 4096

_TOKEN_RE = re.compile(r"<[^<>]+>|&#?\w+;|\s|[^\s<&]+|.", re.DOTALL)
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w-]*)[^<>]*>")


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _size(token: str) -> int:
    """The length Telegram counts for one token (a tag, an entity, a space or a word)."""
    if _TAG_RE.fullmatch(token):
        return 0
    return _utf16_len(html.unescape(token) if token.startswith("&") else token)


def message_length(text: str) -> int:
    return sum(_size(token) for token in _TOKEN_RE.findall(text))


def _short_tokens(line: str, limit: int) -> Iterator[str]:
    for token in _TOKEN_RE.findall(line):
        if _size(token) <= limit:
            yield token
        else:  # one endless word; a character is at most two units
            step = limit // 2
            yield from (token[i : i + step] for i in range(0, len(token), step))


def _break_line(line: str, limit: int) -> list[str]:
    """A line that doesn't fit in a message on its own, broken between words."""
    parts, current, size = [], "", 0
    for token in _short_tokens(line, limit):
        n = _size(token)
        if size + n > limit:
            parts.append(current)
            current, size = "", 0
        current += token
        size += n
    return [*parts, current]


def _balance(parts: list[str]) -> list[str]:
    """Close the tags left open at the end of each part and reopen them in the next one."""
    out = []
    open_tags: list[tuple[str, str]] = []  # (name, the tag as written)
    for part in parts:
        reopened = "".join(tag for _, tag in open_tags)
        for m in _TAG_RE.finditer(part):
            closing, name = m.group(1), m.group(2).lower()
            if not closing:
                open_tags.append((name, m.group(0)))
            elif open_tags and open_tags[-1][0] == name:
                open_tags.pop()
        closed = "".join(f"</{name}>" for name, _ in reversed(open_tags))
        out.append(reopened + part + closed)
    return out


def split_html(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """``text`` as messages of at most ``limit`` characters, split at line boundaries (a
    single line over the limit is broken between words)."""
    if message_length(text) <= limit:
        return [text]
    parts: list[str] = []
    current, size = "", 0
    for line in text.split("\n"):
        for piece in [line] if message_length(line) <= limit else _break_line(line, limit):
            n = message_length(piece)
            if current and size + 1 + n <= limit:
                current += "\n" + piece
                size += 1 + n
            else:
                parts.append(current)
                current, size = piece, n
    parts.append(current)
    # Telegram refuses a message that is only whitespace.
    return [p for p in _balance([p.strip("\n") for p in parts]) if _TAG_RE.sub("", p).strip()]
