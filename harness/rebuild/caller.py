# SPDX-License-Identifier: Apache-2.0
"""Calls our server's tools in-process, the way the tests do, and keeps a ledger of every call."""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.helpers import Tools


@dataclass
class ToolLedger:
    calls: int = 0
    failures: int = 0
    seconds: float = 0.0
    errors: dict[str, int] = field(default_factory=dict)
    examples: list[dict[str, Any]] = field(default_factory=list)


class Caller:
    """One server for one rebuild. ``call`` never raises for a tool error; it records it."""

    def __init__(self, roots: tuple[Path, ...], data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.tools = Tools(data_dir, allowed_roots=roots, data_dir=data_dir, backups=False)
        self.ledger: dict[str, ToolLedger] = defaultdict(ToolLedger)

    async def call(self, name: str, /, **arguments: Any) -> tuple[bool, dict[str, Any]]:
        started = time.monotonic()
        try:
            failed, body = await self.tools.raw(name, **arguments)
        except Exception as exc:  # a crash inside the server is a finding, not a harness error
            failed, body = (
                True,
                {"error": {"kind": "crash", "message": f"{type(exc).__name__}: {exc}"}},
            )
        entry = self.ledger[name]
        entry.calls += 1
        entry.seconds += time.monotonic() - started
        if failed:
            entry.failures += 1
            error = body.get("error", body)
            reason = error.get("reason") or error.get("what") or ""
            key = f"{error.get('kind')}/{reason}: {str(error.get('message'))[:160]}"
            entry.errors[key] = entry.errors.get(key, 0) + 1
            if len(entry.examples) < 3:
                entry.examples.append({"arguments": _short(arguments), "error": error})
        return not failed, body

    async def ok(self, name: str, /, **arguments: Any) -> dict[str, Any] | None:
        good, body = await self.call(name, **arguments)
        return body if good else None

    def summary(self) -> dict[str, Any]:
        return {
            name: {
                "calls": e.calls,
                "failures": e.failures,
                "seconds": round(e.seconds, 2),
                "errors": e.errors,
                "examples": e.examples,
            }
            for name, e in sorted(self.ledger.items())
        }


def _short(value: Any, depth: int = 0) -> Any:
    if isinstance(value, dict):
        return {k: _short(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        items = [_short(v, depth + 1) for v in value[:4]]
        return items + [f"... {len(value) - 4} more"] if len(value) > 4 else items
    return value
