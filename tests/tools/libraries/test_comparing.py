# SPDX-License-Identifier: Apache-2.0
"""Placed items against their library (SC-INV-LIB-023 and 024)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board.access import BoardEdit
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.footprints import instantiate
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.library_compare import compare_footprints
from open_kicad_mcp.kicad.library_form import library_form
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import parse, parse_file
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .test_managing_footprints import turned_board

COMPARE = "compare_with_library"


def codes(out: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(d["category"], d["id"], d["change"]) for d in out["differences"]]


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_sc_inv_lib_023(tools: Tools, tmp_path: Path, major: int) -> None:
    fixture = write_divider_project(tmp_path / "divider", major=major)
    args = {"kind": "symbol", "schematic": str(fixture.schematic), "reference": "R1"}
    out = await tools.ok(COMPARE, **args)
    assert out["identical"], out["differences"]
    assert out["lib_id"] == f"{fixture.symbol_library.stem}:R"
    edit = {"library": str(fixture.symbol_library), "symbol": "R"}
    rename = [{"number": "1", "name": "A"}]
    await tools.ok("edit_library_symbol_pins", action="update", pins=rename, **edit)
    out = await tools.ok(COMPARE, **args)
    assert codes(out) == [("pin", "1", "changed")]
    assert out["differences"][0]["library"] == {"name": "A"}
    assert out["summary"] == {"pin": 1}
    line = {"kind": "polyline", "points": [{"x": 0, "y": 0}, {"x": 1, "y": 1}]}
    await tools.ok("edit_library_symbol_graphics", action="add", shapes=[line], **edit)
    pin = {"number": "9", "type": "input", "x": 0, "y": 10.16}
    await tools.ok("edit_library_symbol_pins", action="add", pins=[pin], **edit)
    await tools.ok("set_library_symbol_metadata", keywords="new", power="global", **edit)
    out = await tools.ok(COMPARE, **args)
    assert ("pin", "9", "removed") in codes(out)
    assert ("attribute", "power", "removed") in codes(out)
    assert ("property", "ki_keywords", "removed") in codes(out)
    assert out["summary"]["graphic"] == 1


async def test_scn_sc_inv_lib_024(tools: Tools, tmp_path: Path) -> None:
    fixture = turned_board(tmp_path / "divider", 10)
    args = {"kind": "footprint", "board": str(fixture.board), "reference": "R2"}
    out = await tools.ok(COMPARE, **args)
    assert out["identical"], out["differences"]
    document = parse_file(fixture.board)
    footprint = next(n for n in document.root.find_all("footprint") if reference_of(n) == "R2")
    pad = next(p for p in footprint.find_all("pad") if p.get(0) == "1")
    size = pad.find("size")
    assert size is not None
    size.set(0, 1.23)
    fixture.board.write_bytes(document.to_bytes())
    out = await tools.ok(COMPARE, **args)
    assert codes(out) == [("pad", "1", "changed")]
    assert out["differences"][0]["placed"]["size"][0] == 1.23


@pytest.mark.parametrize(("side", "rotation"), [("F.Cu", 180), ("B.Cu", -90), ("B.Cu", 37.5)])
def test_library_form_undoes_every_placement(side: str, rotation: float) -> None:
    """A library may hold texts at 180 and 270 degrees, which KiCad turns when it places them."""
    items = "".join(
        f'(fp_text user "T{angle}" (at 1 2 {angle}) (layer "{layer}")'
        " (effects (font (size 1 1) (thickness 0.15)) (justify left)))"
        f'(pad "{angle}" smd rect (at {angle} 1 {angle}) (size 1 2) (layers "{layer[0]}.Cu"))'
        for angle, layer in ((0, "F.SilkS"), (90, "B.SilkS"), (180, "F.Fab"), (270, "F.Cu"))
    )
    items += "".join(
        f'(property "{name}" "{value}" (at 0 {y} 0) (layer "F.SilkS")'
        " (effects (font (size 1 1) (thickness 0.15))))"
        for name, value, y in (("Reference", "REF**", -3), ("Value", "X", 3))
    )
    library = parse(f'(footprint "X" (version 20260206) (layer "F.Cu") {items})').root
    document = blank_board(major=10)
    board = BoardDoc(document, inspect(document), "")
    placed, _ = instantiate(
        library,
        BoardEdit(board, live=False),
        lib_id="L:X",
        reference="U1",
        at=(12.3, 45.6),
        rotation=rotation,
        side=side,
    )
    mine, theirs = library_form(placed, board), library_form(library, board)
    assert compare_footprints(mine, theirs, board.layers, linked=False) == []


async def test_missing_library_is_a_result(tools: Tools, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "divider")
    symbol = {"kind": "symbol", "schematic": str(fixture.schematic)}
    board = {"kind": "footprint", "board": str(fixture.board)}
    for where, item in ((symbol, "Nope:X"), (board, f"{fixture.footprint_library.stem}:Nope")):
        out = await tools.ok(COMPARE, **where, reference="R1", library_item=item)
        assert (out["library_found"], out["identical"]) == (False, False)
        assert codes(out) == [("library_missing", item, "added")]
        error = await tools.fail(COMPARE, **where, reference="Q77")
        assert error["kind"] == "not_found"
    other = await tools.ok(
        COMPARE, **symbol, reference="R1", library_item=f"{fixture.symbol_library.stem}:Conn_01x03"
    )
    assert other["library_found"]
    assert other["summary"]["pin"] >= 3
    for args in ({"kind": "symbol"}, {**board, "kind": "symbol"}, {**symbol, **board}):
        assert (await tools.fail(COMPARE, reference="R1", **args))["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_scn_sc_inv_lib_023_and_024_with_kicad(
    kicad_install: SandboxInstall, tmp_path: Path, world: Any
) -> None:
    """Files that KiCad saved again are still the same as the library, and both can be drawn."""
    major = int(kicad_install.version.split(".")[0])
    tools = Tools(tmp_path, kicad_cli=str(kicad_install.cli))
    fixture: FixtureProject = turned_board(tmp_path / "divider", major)
    # kicad-cli 9 cannot save a design again.
    for kind, path in (("sch", fixture.schematic), ("pcb", fixture.board)) if major >= 10 else ():
        subprocess.run(
            [str(kicad_install.cli), kind, "upgrade", "--force", str(path)],
            env=private_env(tmp_path / "env"),
            check=True,
            timeout=90,
        )
    out_dir = tmp_path / "pictures"
    for args in (
        {"kind": "symbol", "schematic": str(fixture.schematic)},
        {"kind": "footprint", "board": str(fixture.board)},
    ):
        for reference in ("R1", "R2", "J1"):
            visual = {"output_dir": str(out_dir / reference)}
            out = await tools.ok(COMPARE, reference=reference, visual=visual, **args)
            assert out["identical"], (reference, out["differences"])
            placed, library, diff = (Path(p).read_text() for p in out["visual"].values())
            assert placed == library
            assert "#E02020" in diff
            assert "#2060E0" in diff
    mine = tmp_path / "pictures/R1/diff.svg"
    mine.write_text("<svg/>")
    error = await tools.fail(
        COMPARE, reference="R1", visual={"output_dir": str(mine.parent)}, **args
    )
    assert error["kind"] == "conflict"
