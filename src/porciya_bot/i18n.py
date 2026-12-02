"""Tiny YAML-based i18n helper.

Usage: ``t("help.text", lang="uk", name="Олег")``. Keys are dot-separated paths into
``locales/<lang>.yaml``. A value can be a string or a list of strings; for lists ``t``
picks a random variant (handy for rotating funny templates). Missing keys fall back to the
default language, then to the key itself, so a missing translation never crashes a handler.
"""

from __future__ import annotations

import logging
import random
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

_catalogs: dict[str, dict[str, Any]] = {}
_default_lang = "uk"


def load_locales(locales_dir: Path, default_language: str = "uk") -> None:
    global _default_lang
    _catalogs.clear()
    for path in sorted(locales_dir.glob("*.yaml")):
        with path.open(encoding="utf-8") as f:
            _catalogs[path.stem] = yaml.safe_load(f) or {}
    if default_language not in _catalogs:
        raise RuntimeError(f"Locale file for default language '{default_language}' not found")
    _default_lang = default_language


def available_languages() -> list[str]:
    return sorted(_catalogs)


def default_language() -> str:
    return _default_lang


def _lookup(lang: str, key: str) -> Any:
    node: Any = _catalogs.get(lang)
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def raw(key: str, lang: str | None = None) -> Any:
    """Return the raw value (string, list or dict) for a key."""
    lang = lang or _default_lang
    value = _lookup(lang, key)
    if value is None and lang != _default_lang:
        value = _lookup(_default_lang, key)
    return value


def variants(key: str, lang: str | None = None) -> list[str]:
    value = raw(key, lang)
    if value is None:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def t(key: str, lang: str | None = None, *, rng: random.Random | None = None, **kwargs: Any) -> str:
    value = raw(key, lang)
    if value is None:
        log.warning("missing i18n key", extra={"key": key, "lang": lang})
        return key
    if isinstance(value, list):
        value = (rng or random).choice(value) if value else key
    text = str(value)
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            log.warning("bad i18n format args", extra={"key": key})
    return text
