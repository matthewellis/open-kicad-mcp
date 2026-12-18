# SPDX-License-Identifier: Apache-2.0
"""The agent's working, as a readable timeline: what it said, each tool call and each result.

Claude Code's ``--print`` stream marks where the model thought but does not include the thinking
itself (the blocks arrive empty), so the timeline shows where thinking happened and relies on the
agent's own narration (see ``NARRATE`` in ``session``) for its reasons.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PREFIX = "mcp__okm__"
ARGS_CHARS = 400
RESULT_CHARS = 800


@dataclass(frozen=True)
class Step:
    kind: str  # "say", "think", "call", "result", "error", "end"
    text: str
    tool: str = ""


def _short(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + f" … ({len(text)} chars)"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, Mapping))
    return ""


class Tracer:
    """Turns stream-json events into steps, remembering which call each result answers."""

    def __init__(self) -> None:
        self._names: dict[str, str] = {}

    def steps(self, event: Mapping[str, Any]) -> list[Step]:
        kind = event.get("type")
        content = (event.get("message") or {}).get("content")
        blocks = [b for b in content if isinstance(b, Mapping)] if isinstance(content, list) else []
        found: list[Step] = []
        if kind == "assistant":
            for block in blocks:
                if block.get("type") == "text" and str(block.get("text", "")).strip():
                    found.append(Step("say", str(block["text"]).strip()))
                elif block.get("type") == "thinking":
                    found.append(Step("think", str(block.get("thinking") or "").strip()))
                elif block.get("type") == "tool_use":
                    name = str(block.get("name", "")).removeprefix(PREFIX)
                    self._names[str(block.get("id", ""))] = name
                    found.append(Step("call", _short(block.get("input", {}), ARGS_CHARS), name))
        elif kind == "user":
            for block in blocks:
                if block.get("type") != "tool_result":
                    continue
                name = self._names.get(str(block.get("tool_use_id", "")), "?")
                text = _short(_result_text(block.get("content")), RESULT_CHARS)
                found.append(Step("error" if block.get("is_error") else "result", text, name))
        elif kind == "result":
            found.append(Step("end", str(event.get("result") or "")))
        return found


def markdown(events: Iterable[Mapping[str, Any]], title: str) -> str:
    """The whole timeline as Markdown."""
    tracer = Tracer()
    lines = [f"# Agent trace: {title}", ""]
    call = 0
    hidden_thinking = 0
    for event in events:
        for step in tracer.steps(event):
            if step.kind == "think":
                if step.text:
                    lines += ["> _thinking:_ " + step.text.replace("\n", "\n> "), ""]
                else:
                    hidden_thinking += 1
            elif step.kind == "say":
                lines += [step.text, ""]
            elif step.kind == "call":
                call += 1
                lines += [f"**{call}. `{step.tool}`** `{step.text}`", ""]
            elif step.kind == "error":
                lines += [f"> **error from `{step.tool}`:** {step.text}", ""]
            elif step.kind == "result":
                lines += ["<details><summary>result</summary>", "", "```", step.text, "```",
                          "", "</details>", ""]  # fmt: skip
            elif step.kind == "end":
                lines += ["---", "", "## Final message", "", step.text, ""]
    if hidden_thinking:
        note = (
            f"_The model thought {hidden_thinking} times; Claude Code does not pass the "
            "thinking text on, so only the narration shows its reasons._\n"
        )
        lines.insert(2, note)
    return "\n".join(lines)


def read_events(path: Path) -> list[dict[str, Any]]:
    events = []
    for line in path.read_text("utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


class Live:
    """Prints the agent's narration, calls and errors to the terminal as they arrive."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.tracer = Tracer()
        self.started = time.monotonic()
        self.calls = 0

    def feed(self, event: Mapping[str, Any]) -> None:
        if not self.enabled:
            return
        for step in self.tracer.steps(event):
            clock = f"{(time.monotonic() - self.started) / 60:5.1f}m"
            if step.kind == "say":
                for i, line in enumerate(step.text.splitlines() or [""]):
                    _out(f"{clock if i == 0 else ' ' * len(clock)}  {line}")
            elif step.kind == "call":
                self.calls += 1
                _out(f"{clock}  → {self.calls}. {step.tool} {_short(step.text, 160)}")
            elif step.kind == "error":
                _out(f"{clock}  ✗ {step.tool}: {_short(step.text, 300)}")


def _out(text: str) -> None:
    print(f"    {text}", file=sys.stderr, flush=True)  # noqa: T201
