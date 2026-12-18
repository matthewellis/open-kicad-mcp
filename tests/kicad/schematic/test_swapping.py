# SPDX-License-Identifier: Apache-2.0
"""Giving placed symbols another definition, also checked by KiCad (A-SCH-18 to 20)."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import DesignTrace, walk_hierarchy
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, SheetResult, edit_schematic
from open_kicad_mcp.kicad.schematic.embedding import embedded
from open_kicad_mcp.kicad.schematic.fields import require_units
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.swapping import (
    Refreshed,
    Swap,
    Swapped,
    refresh_definitions,
    swap_symbols,
)
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.kicad.board_fakes import context
from tests.tools.schematic.builder import SYMBOLS, Design, P, write_library

from .oracle import kicad_nets, traced_nets


@pytest.fixture(autouse=True)
def _library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    # Like R, with pin 2 a step further down.
    monkeypatch.setitem(SYMBOLS, "RLONG", [P("1", (0, 3.81, 270)), P("2", (0, -5.08, 90))])
    monkeypatch.setitem(SYMBOLS, "RTWIN", [P("1", (0, 3.81, 270)), P("2", (0, -3.81, 90), "B")])
    write_library(tmp_path, ["R", "RLONG", "RTWIN", "OPAMP2"])


async def swap(
    path: Path, reference: str, lib_id: str, *, allow: bool = False
) -> SheetResult[Swapped]:
    def plan(edit: SheetEdit) -> Swapped:
        swaps = [Swap(s, lib_id) for s in require_units(edit.root, reference)]
        return swap_symbols(edit, swaps, allow_pin_moves=allow, take_fields=True)

    return await edit_schematic(context(path.parent), str(path), plan)


async def refresh(path: Path, *, allow: bool = False) -> SheetResult[Refreshed]:
    return await edit_schematic(
        context(path.parent), str(path), lambda e: refresh_definitions(e, allow_pin_moves=allow)
    )


def wired(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 50.8), 90)
    design.root.symbol("R", "R2", (76.2, 50.8), value="10k")
    design.root.wire((54.61, 50.8), (76.2, 50.8 - 3.81))
    design.root.label("OUT", (76.2, 54.61))
    design.root.no_connect((46.99, 50.8))
    return design.write()


def symbol(root: Node, reference: str) -> Node:
    return require_units(root, reference)[0]


async def test_replace_keeps_what_the_user_set(tmp_path: Path) -> None:
    path = wired(tmp_path)
    before = traced_nets(DesignTrace(walk_hierarchy(path)))
    for reference, value in (("R1", "RTWIN"), ("R2", "10k")):
        result = await swap(path, reference, "lib:RTWIN")
        assert node_property(symbol(result.root, reference), "Value") == value
    assert traced_nets(DesignTrace(walk_hierarchy(path))) == before


async def test_moved_pins(tmp_path: Path) -> None:
    path = wired(tmp_path)
    saved = path.read_bytes()
    with pytest.raises(OkmError) as caught:
        await swap(path, "R2", "lib:RLONG")
    assert caught.value.kind is ErrorKind.PLAN_BLOCKED
    assert [r["code"] for r in caught.value.fields["reasons"]] == ["connected_pin_moved"]
    assert path.read_bytes() == saved
    result = await swap(path, "R2", "lib:RLONG", allow=True)
    assert [c.number for c in result.value.moves.broken] == ["2"]
    # The flag is on pin 1 of R1, which stays; pin 2 of R1 is wired.
    with pytest.raises(OkmError):
        await swap(path, "R1", "lib:RLONG")
    with pytest.raises(OkmError) as caught:
        await swap(path, "R1", "lib:OPAMP2")
    assert "connected_pin_moved" in {r["code"] for r in caught.value.fields["reasons"]}


async def test_refresh(tmp_path: Path) -> None:
    path = wired(tmp_path)
    result = await refresh(path)
    assert (result.changed, result.value.unchanged) == (False, ["lib:R"])
    document = parse(path.read_bytes())
    library = document.root.find("lib_symbols")
    cached = embedded(document.root, "lib:R")
    assert library is not None
    assert cached is not None
    length = next(n for n in cached.walk() if n.head == "length")
    length.set(0, 2.54)
    path.write_bytes(document.to_bytes())
    assert (await refresh(path)).value.updated == ["lib:R"]
    library.remove(cached)
    path.write_bytes(document.to_bytes())
    assert (await refresh(path)).value.injected == ["lib:R"]
    SYMBOLS["R"], old = SYMBOLS["RLONG"], SYMBOLS["R"]
    try:
        write_library(tmp_path, ["R"])
    finally:
        SYMBOLS["R"] = old
    result = await refresh(path)
    assert (result.changed, result.value.pins_moved) == (False, {"lib:R": ["2"]})
    result = await refresh(path, allow=True)
    assert result.value.updated == ["lib:R"]


@pytest.mark.kicad
async def test_kicad_sees_the_same_nets(runner: CliRunner, major: int, tmp_path: Path) -> None:
    path = wired(tmp_path, major)
    write_library(tmp_path, ["R", "RTWIN"], major=major)
    before = kicad_nets(await export_netlist(runner, path))
    for reference in ("R1", "R2"):
        await swap(path, reference, "lib:RTWIN")
    await refresh(path, allow=True)
    netlist = await export_netlist(runner, path)
    assert kicad_nets(netlist) == before
    report, _ = await run_erc(runner, path)
    assert not {v.rule for v in report.violations} & {"lib_symbol_mismatch", "lib_symbol_issues"}
