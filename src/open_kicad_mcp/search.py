# SPDX-License-Identifier: Apache-2.0
"""Tool search ranking (A-META-02)."""

from __future__ import annotations

import re
from collections.abc import Iterable

from .toolsets import MODE_ALLOWS, Registry, ToolSpec

#: Our own table: each query word also matches the words on the right.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "component": ("footprint", "symbol"),
    "part": ("symbol", "component"),
    "fabrication": ("gerber", "manufacturing"),
    "trace": ("track",),
    "preferences": ("config",),
    "settings": ("config",),
}
_PHRASES = {"design rule check": "drc", "electrical rule check": "erc", "bill of materials": "bom"}
_TOKEN_MAX = 4 + 2.5 + 0.75
_EXACT = 10


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[\W_]+", text.casefold()) if len(t) >= 2 or t.isdigit()]


def _token_score(token: str, tool: ToolSpec, group: str) -> float:
    name_tokens = tool.name.split("_")
    if token in name_tokens:
        score = 4.0
    elif len(token) >= 3 and any(t.startswith(token) for t in name_tokens):
        score = 3.0
    elif token in tool.name:
        score = 2.0
    else:
        score = 0.0
    if hits := _tokens(tool.description).count(token):
        score += min(1.5 + 0.25 * (hits - 1), 2.5)
    return score + (0.75 if token in _tokens(group) else 0)


def search(
    registry: Registry, query: str, mode: str, loaded: Iterable[str]
) -> tuple[list[tuple[ToolSpec, str | None, float]], bool]:
    """Return (tool, toolset, score) best first, and whether matching was relaxed to any-word."""
    text = query.casefold().strip()
    for phrase, word in _PHRASES.items():
        text = text.replace(phrase, word)
    tokens = list(dict.fromkeys(_tokens(text)))
    if not tokens:
        return [], False
    exact_name = "_".join(_tokens(query))
    best = _EXACT + _TOKEN_MAX * len(tokens)
    strict: list[tuple[ToolSpec, str | None, float]] = []
    loose: list[tuple[ToolSpec, str | None, float]] = []
    for tool, owner in registry.tools.values():
        if tool.mode_class not in MODE_ALLOWS[mode]:
            continue
        group = f"{owner} {registry.toolsets[owner].description}" if owner else ""
        scores = [
            max(_token_score(word, tool, group) for word in (token, *SYNONYMS.get(token, ())))
            for token in tokens
        ]
        if not any(scores):
            continue
        total = (sum(scores) + (_EXACT if tool.name == exact_name else 0)) / best
        (strict if all(scores) else loose).append((tool, owner, round(total, 4)))
    active = set(loaded)
    matches = strict or loose
    # sorted() is stable, so registry order settles the remaining ties
    ranked = sorted(matches, key=lambda m: (-m[2], m[1] is not None and m[1] not in active))
    return ranked, not strict and bool(loose)
