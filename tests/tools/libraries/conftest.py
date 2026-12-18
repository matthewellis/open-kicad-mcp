# SPDX-License-Identifier: Apache-2.0
"""A private KiCad config and private stock folders, so no test reads the developer's."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.documents import LibTableRow, library_table
from open_kicad_mcp.kicad.formats import FileType
from tests.helpers import Tools

Row = tuple[str, str] | tuple[str, str, str]


class World:
    """Folders laid out like a KiCad 10 install, with helpers that write libraries."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config/10.0"
        self.symbols = root / "stock/symbols"
        self.footprints = root / "stock/footprints"
        self.template = root / "stock/template"
        self.project = root / "project"
        for folder in (self.config, self.symbols, self.footprints, self.template, self.project):
            folder.mkdir(parents=True)
        (self.project / "p.kicad_pro").write_text("{}")

    def table(self, path: Path, rows: Iterable[Row]) -> Path:
        """A library table of (name, uri) or (name, uri, type) rows."""
        head = FileType.SYMBOL_LIB_TABLE if "sym" in path.name else FileType.FOOTPRINT_LIB_TABLE
        lines = [LibTableRow(r[0], r[1], r[2] if len(r) == 3 else "KiCad") for r in rows]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(library_table(head, lines).to_bytes())
        return path

    def symbol_library(self, path: Path, *symbols: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(symbols)
        path.write_text(f'(kicad_symbol_lib (version 20251024) (generator "t")\n{body}\n)\n')
        return path

    def footprint(self, path: Path, *items: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(items)
        path.write_text(f'(footprint "{path.stem}" (version 20260206) (layer "F.Cu")\n{body}\n)\n')
        return path


def pin(number: str, name: str = "", x: float = 0, y: float = 0, kind: str = "passive") -> str:
    return f'(pin {kind} line (at {x} {y} 0) (length 2.54) (name "{name}") (number "{number}"))'


def symbol(name: str, *units: str, extends: str | None = None, **properties: str) -> str:
    """One library symbol. Each unit is the content of ``<name>_<n>_1``, counted from 0."""
    fields = {"Reference": "U", "Value": name, **properties}
    parts = [f'(extends "{extends}")'] if extends else []
    parts += [f'(property "{k.replace("_", " ")}" "{v}" (at 0 0 0))' for k, v in fields.items()]
    parts += [f'(symbol "{name}_{i}_1" {body})' for i, body in enumerate(units)]
    return f'(symbol "{name}" {" ".join(parts)})'


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    for name in [n for n in os.environ if n.startswith("KICAD")]:
        monkeypatch.delenv(name)
    made = World(tmp_path)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("KICAD_DOCUMENTS_HOME", str(tmp_path / "documents"))
    monkeypatch.setenv("KICAD10_SYMBOL_DIR", str(made.symbols))
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(made.footprints))
    monkeypatch.setenv("KICAD10_TEMPLATE_DIR", str(made.template))
    return made


@pytest.fixture
def tools(tmp_path: Path, world: World) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))
