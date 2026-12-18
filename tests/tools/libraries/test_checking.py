# SPDX-License-Identifier: Apache-2.0
"""check_library_item: symbol and footprint checker rules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .conftest import World, pin, symbol

SMD = '(layers "F.Cu" "F.Paste" "F.Mask")'
REFS = (
    '(property "Reference" "REF**" (at 0 -3 0) (layer "F.SilkS"))',
    '(fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.Fab"))',
)
COURTYARD = '(fp_rect (start -3 -3) (end 3 3) (stroke (width 0.05)) (layer "F.CrtYd"))'


def rules(result: dict[str, Any], item: str | None = None) -> set[str]:
    return {f["rule"] for f in result["findings"] if item is None or f["item"] == item}


def symbols(world: World) -> Path:
    bad = symbol(
        "BAD_Sym",
        pin("1", "A", 0.5, 0, "power_in")
        + pin("1", "B", 0, 2.54, "power_in")
        + pin("2", "C", 0, 2.54, "power_in"),
        Reference="?",
    ).replace('(property "Reference"', '(power) (property "Reference"', 1)
    good = symbol("GOOD", pin("1", "A", 0, 0) + pin("2", "B", 0, 2.54), Reference="R")
    return world.symbol_library(world.project / "L.kicad_sym", bad, good)


async def test_scn_sc_inv_lib_025(tools: Tools, world: World) -> None:
    library = symbols(world)
    result = await tools.ok("check_library_item", kind="symbol", library=str(library))
    assert result["items_checked"] == 2
    assert rules(result, "GOOD") == set()
    assert rules(result, "BAD_Sym") == {
        "pin_off_grid",
        "duplicate_pin_number",
        "overlapping_pins",
        "invalid_reference_prefix",
        "power_symbol_pin_count",
    }
    off = next(f for f in result["findings"] if f["rule"] == "pin_off_grid")
    assert off["location"] == {"x": 0.5, "y": 0.0}
    assert off["pins"] == ["1"]
    assert result["coordinate_space"] == "symbol_local_y_up"
    one = await tools.ok(
        "check_library_item",
        kind="symbol",
        library=str(library),
        name="BAD_Sym",
        checks=["pin_off_grid"],
        grid=0.02,
    )
    assert (one["items_checked"], one["findings"]) == (1, [])
    error = await tools.fail(
        "check_library_item", kind="symbol", library=str(library), checks=["pads_overlap"]
    )
    assert error["reason"] == "unknown_check"
    assert "pin_off_grid" in error["valid_checks"]


def footprints(world: World) -> Path:
    folder = world.project / "F.pretty"
    world.footprint(
        folder / "BAD_Fp.kicad_mod",
        '(net_tie_pad_groups "1, 9")',
        *REFS,
        f'(pad "1" smd rect (at 0 0) (size 2 2) {SMD})',
        f'(pad "2" smd rect (at 1 0) (size 2 2) {SMD})',
        '(pad "3" thru_hole circle (at 5 0) (size 1.5 1.5) (drill 2) (layers "*.Cu" "*.Mask"))',
    )
    world.footprint(
        folder / "GOOD.kicad_mod",
        *REFS,
        COURTYARD,
        f'(pad "1" smd rect (at -1 0) (size 1 1) {SMD})',
        f'(pad "2" smd rect (at 1 0) (size 1 1) {SMD})',
        '(pad "3" thru_hole oval (at 0 2) (size 2 1.4) (drill oval 1.2 0.6) '
        '(layers "*.Cu" "*.Mask"))',
    )
    return folder


async def test_scn_sc_inv_lib_026(tools: Tools, world: World, tmp_path: Path) -> None:
    folder = footprints(world)
    result = await tools.ok("check_library_item", kind="footprint", library=str(folder))
    assert rules(result, "GOOD") == set(), result["findings"]
    assert rules(result, "BAD_Fp") == {
        "courtyard_missing",
        "pads_overlap",
        "hole_larger_than_pad",
        "net_tie_pad_missing",
    }
    overlap = next(f for f in result["findings"] if f["rule"] == "pads_overlap")
    assert overlap["pads"] == ["1", "2"]
    assert overlap["pins"] == []
    assert result["counts"]["pads_overlap"] == 1
    fixture = write_divider_project(tmp_path / "board")
    checks = [*result["counts"], "mask_paste_mismatch", "pad_off_grid"]
    placed = await tools.ok(
        "check_library_item",
        kind="footprint",
        board=str(fixture.board),
        reference="R1",
        checks=checks,
    )
    assert (placed["items_checked"], placed["findings"]) == (1, [])
    error = await tools.fail(
        "check_library_item", kind="footprint", board=str(fixture.board), reference="R99"
    )
    assert error["kind"] == "not_found"


async def test_placed_symbol_and_limits(tools: Tools, world: World, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "sch")
    result = await tools.ok(
        "check_library_item", kind="symbol", schematic=str(fixture.schematic), reference="R1"
    )
    assert result["items_checked"] == 1
    assert result["findings"] == []
    error = await tools.fail("check_library_item", kind="symbol", schematic=str(fixture.schematic))
    assert (error["field"], error["reason"]) == ("reference", "missing")
    library = symbols(world)
    capped = await tools.ok("check_library_item", kind="symbol", library=str(library), limit=1)
    assert len(capped["findings"]) == 1
    assert capped["truncated"] is True


async def test_stacked_and_jumpers(tools: Tools, world: World) -> None:
    stacked = symbol("S", pin("[1-3]", "A", 0, 0) + pin("2", "B", 0, 2.54), Reference="U")
    hidden = pin("4", "GND", 0, 5.08, "power_in").replace("(length", "(hide yes) (length")
    power = symbol("P", hidden + hidden.replace("5.08", "7.62"), Reference="U")
    jumper = symbol("J", pin("1", "A", 0, 0) + pin("1", "B", 0, 2.54), Reference="JP")
    jumper = jumper.replace(
        '(property "Reference"', '(duplicate_pin_numbers_are_jumpers yes) (property "Reference"', 1
    )
    library = world.symbol_library(world.project / "S.kicad_sym", stacked, power, jumper)
    result = await tools.ok("check_library_item", kind="symbol", library=str(library))
    assert rules(result, "S") == {"stacked_pin_overlap"}
    found = {(f["item"], f["rule"]): f for f in result["findings"]}
    assert found["P", "duplicate_pin_number"]["severity"] == "warning"
    assert rules(result, "J") == set()
