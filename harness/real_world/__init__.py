# SPDX-License-Identifier: Apache-2.0
"""The real-world design catalog and the checks that read its designs in place.

The designs live outside the repo, in ``~/.local/share/okm-real-world`` (or
``$OKM_REAL_WORLD_DIR``). Nothing here copies them, and nothing writes beside them.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CATALOG = Path(__file__).resolve().parent / "catalog.json"
DEFAULT_ROOT = Path.home() / ".local" / "share" / "okm-real-world"
#: The S-expression files that the round trip reads.
KINDS = (".kicad_sch", ".kicad_pcb", ".kicad_sym", ".kicad_mod")
#: Tiers that are fetched; tier C is only listed.
FETCHED_TIERS = ("A", "B")

# Tooling repos (AI, agent or MCP projects for KiCad) are left out of the catalog; this list only
# holds designs. The catalog already drops them; this screen checks again before any is opened.
_SCREEN = re.compile(r"mcp|claude|\bllms?\b|agentic|ai-agent|agent-skill", re.IGNORECASE)
_TOOLING_SCREEN = re.compile(r"\b(ai|agents?|mcp)\b", re.IGNORECASE)
_NAME_SCREEN = re.compile(r"(?:^|[-_/.])ai(?:$|[-_/.])", re.IGNORECASE)


def root() -> Path:
    return Path(os.environ.get("OKM_REAL_WORLD_DIR") or DEFAULT_ROOT)


@dataclass(frozen=True)
class Design:
    name: str
    tier: str
    category: str
    kicad_major: int | None

    @property
    def folder(self) -> Path:
        return root() / self.name.replace("/", "__")

    def files(self, kinds: tuple[str, ...] = KINDS) -> Iterator[Path]:
        """The design's files of these kinds, in a stable order, never following links."""
        for dirpath, dirnames, filenames in os.walk(self.folder, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.suffix in kinds and not path.is_symlink():
                    yield path


def screened(entry: dict[str, Any]) -> bool:
    """Whether a catalog entry passes the screen and may be opened."""
    text = " ".join(
        [str(entry.get("name", "")), str(entry.get("description") or "")]
        + [str(t) for t in entry.get("topics") or []]
    )
    if _SCREEN.search(text) or _NAME_SCREEN.search(str(entry.get("name", ""))):
        return False
    return not (entry.get("category") == "tooling" and _TOOLING_SCREEN.search(text))


def catalog_entries() -> list[dict[str, Any]]:
    """Every catalog entry, screened or not. Open only those that ``screened`` accepts."""
    return json.loads(CATALOG.read_text())["designs"]


def designs(tiers: tuple[str, ...] = FETCHED_TIERS) -> list[Design]:
    """The catalog's designs of these tiers that pass the screen."""
    entries = catalog_entries()
    return [
        Design(e["name"], e["tier"], e["category"], e.get("kicad_major"))
        for e in entries
        if e["tier"] in tiers and screened(e)
    ]
