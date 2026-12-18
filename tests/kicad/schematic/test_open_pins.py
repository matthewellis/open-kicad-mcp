# SPDX-License-Identifier: Apache-2.0
"""Pins of the electrical type no_connect, which KiCad never joins to anything."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.schematic import SheetGraph, walk_hierarchy
from open_kicad_mcp.kicad.schematic.checks import net_merges
from tests.tools.schematic import builder
from tests.tools.schematic.builder import Design, P, Sheet

from .oracle import assert_same_nets, traced_nets

KINDS = {"label": "L", "global_label": "G", "hierarchical_label": "H", "power": "P"}


@pytest.fixture(autouse=True)
def twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A part with pin 5 on both sides."""
    pins = [P("5", (-7.62, 0, 0)), P("5", (7.62, 0, 180))]
    monkeypatch.setitem(builder.SYMBOLS, "TWICE", pins)


def name_at(sheet: Sheet, kind: str, text: str, at: tuple[float, float]) -> None:
    if kind == "power":
        sheet.power(text, at)
    else:
        sheet.label(text, at, kind=kind)


@pytest.mark.kicad
async def test_open_pins_match_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    """A named open pin alone, wired to a resistor, wired to another one, and joined by name."""
    design = Design(tmp_path / "p", major=major)
    root = design.root
    for row, (kind, text) in enumerate(KINDS.items()):
        y = 50.8 + 30.48 * row
        for i, x in enumerate((50.8, 101.6, 152.4)):
            root.symbol("IC", f"U{row}{i}", (x, y))  # pin 7 is open, at (x + 7.62, y)
            name_at(root, kind, f"{text}{i % 2}", (round(x + 7.62, 4), y))
        root.wire((109.22, y), (121.92, y))
        root.symbol("R", f"R{row}1", (121.92, round(y + 3.81, 4)))
        root.wire((160.02, y), (172.72, y))
        root.symbol("IC", f"V{row}", (165.1, y))
        root.symbol("R", f"R{row}0", (203.2, round(y + 3.81, 4)))
        name_at(root, kind, f"{text}0", (203.2, y))
    trace = await assert_same_nets(runner, design.write())
    nets = {name: pins for pins, name in traced_nets(trace).items() if name}
    names = {"/L", "G", "/H", "P"}
    assert nets.keys() == {f"{n}{i}" for n in names for i in (0, 1)}
    assert not any(pin == "7" for pins in nets.values() for _, pin in pins)


@pytest.mark.parametrize("kind", KINDS)
def test_names_on_open_pins_still_guard_edits(tmp_path: Path, kind: str) -> None:
    """Joining two named nets at an open pin is a merge, because the wires meet there."""
    design = Design(tmp_path)
    design.root.symbol("IC", "U1", (50.8, 50.8))
    name_at(design.root, kind, "A", (58.42, 50.8))
    design.root.label("B", (76.2, 50.8))
    before = SheetGraph(walk_hierarchy(design.write()).root.root)
    design.root.wire((58.42, 50.8), (76.2, 50.8))
    after = SheetGraph(walk_hierarchy(design.write()).root.root)
    assert [m.names for m in net_merges(before, after)] == [("A", "B")]


def test_repeated_pin_numbers_are_told_apart(tmp_path: Path) -> None:
    """Two pins 5 on different nets do not make every edit of the sheet look like a merge."""
    design = Design(tmp_path)
    design.root.symbol("TWICE", "U1", (50.8, 50.8))
    design.root.label("A", (43.18, 50.8))
    design.root.label("B", (58.42, 50.8))
    before = SheetGraph(walk_hierarchy(design.write()).root.root)
    design.root.wire((25.4, 25.4), (50.8, 25.4))
    after = SheetGraph(walk_hierarchy(design.write()).root.root)
    assert net_merges(before, after) == []


@pytest.mark.kicad
async def test_jumpered_pins_match_kicad(
    runner: CliRunner, major: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symbol can join its own pins: those with equal numbers, or the groups that it lists."""
    if major < 10:
        pytest.skip("jumpered pins are new in KiCad 10")
    pins = [
        *(P(str(n), (-7.62, -2.54 * n, 0), unit=1) for n in (1, 2)),
        P("3", (7.62, 0, 180), type="no_connect"),
        *(P("5", (7.62, -2.54 * n, 180), unit=n) for n in (1, 2)),
        P("5", (7.62, -7.62, 180), unit=1),
    ]
    monkeypatch.setitem(builder.SYMBOLS, "JUMPER", pins)
    design = Design(tmp_path / "p", major=major)
    for unit in (1, 2):
        x = 50.8 * unit
        design.root.symbol("JUMPER", "U1", (x, 50.8), unit=unit)
        design.root.label(f"N{unit}", (round(x + 7.62, 4), round(50.8 + 2.54 * unit, 4)))
    design.root.symbol("R", "R1", (58.42, 62.23))  # on the second pin 5 of unit 1
    design.root.label("G", (43.18, 53.34))
    design.root.symbol("R", "R2", (43.18, 59.69))  # on pin 2
    root = design.write()
    tokens = '(duplicate_pin_numbers_are_jumpers yes) (jumper_pin_groups ("1" "2" "3"))'
    name = '(symbol "lib:JUMPER"'
    root.write_text(root.read_text().replace(name, f"{name} {tokens}"))
    trace = await assert_same_nets(runner, root)
    nets = {name: pins for pins, name in traced_nets(trace).items() if name}
    assert nets["/N1"] == {("U1", "5"), ("R1", "1")}
    assert nets["/N2"] == {("U1", "5")}
    assert nets["/G"] == {("U1", "1"), ("U1", "2"), ("U1", "3"), ("R2", "1")}
