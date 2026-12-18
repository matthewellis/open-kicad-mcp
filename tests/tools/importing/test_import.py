# SPDX-License-Identifier: Apache-2.0
"""import_eagle_project and import_board without KiCad: the converter, names, tables, errors."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.eagle import convert, read_xml
from open_kicad_mcp.kicad.sexpr import parse, parse_file
from tests.fixtures.eagle import SCHEMATIC, write_eagle
from tests.helpers import Tools


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


def test_converter_structure(tmp_path: Path) -> None:
    write_eagle(tmp_path)
    made = convert(tmp_path / "demo.sch", "demo")
    assert set(made.files) == {"demo.kicad_sch", "demo_1.kicad_sch", "demo_2.kicad_sch"}
    counts = made.counts
    assert (counts.sheets, counts.symbols, counts.placements) == (2, 3, 7)  # the frame is skipped
    assert counts.dangling_wires == 0
    root = parse(made.files["demo.kicad_sch"]).root
    assert [s.find("property").get(1) for s in root.find_all("sheet")] == ["Sheet1", "Sheet2"]  # type: ignore[union-attr]
    first = parse(made.files["demo_1.kicad_sch"]).root
    second = parse(made.files["demo_2.kicad_sch"]).root
    # VIN is on both sheets, so it gets global labels; FB only on one, so a local label.
    assert {g.get(0) for g in first.find_all("global_label")} == {"VIN"}
    assert {g.get(0) for g in second.find_all("global_label")} == {"VIN"}
    assert {g.get(0) for g in first.find_all("label")} == {"FB"}
    # No label for the unnamed net N$1, nor for the supply-only GND net.
    assert "N$1" not in made.files["demo_1.kicad_sch"].decode()
    paths = {p.get(0) for p in second.walk() if p.head == "path"}
    assert all(p is not None and p.startswith(f"/{made.root_uuid}/") for p in paths)
    library = parse(made.library).root
    assert {s.get(0) for s in library.find_all("symbol")} == {"okm_R", "okm_LM358", "okm_GND"}


def test_untrusted_xml_is_refused(tmp_path: Path) -> None:
    bomb = tmp_path / "bomb.sch"
    bomb.write_text('<?xml version="1.0"?><!DOCTYPE e [<!ENTITY a "aaaa">]><eagle>&a;</eagle>')
    with pytest.raises(OkmError) as caught:
        read_xml(bomb, "schematic_file")
    assert caught.value.reason == "entities_refused"
    binary = tmp_path / "old.sch"
    binary.write_bytes(b"\x10\x80\x00\x00binary")
    with pytest.raises(OkmError) as caught:
        read_xml(binary, "schematic_file")
    assert caught.value.reason == "not_eagle_xml"
    other = tmp_path / "other.sch"
    other.write_text("<kicad/>")
    with pytest.raises(OkmError) as caught:
        read_xml(other, "schematic_file")
    assert caught.value.reason == "not_eagle_xml"


async def test_scn_sc_prj_043(tools: Tools, tmp_path: Path) -> None:
    # Without kicad-cli the board half fails and the schematic half is still written.
    board = write_eagle(tmp_path / "e")
    out = tmp_path / "e" / "demo"
    out.mkdir()
    (out / "sym-lib-table").write_text(
        '(sym_lib_table (version 7)\n  (lib (name "Other")(type "KiCad")(uri "/x.kicad_sym")'
        '(options "")(descr ""))\n)\n'
    )
    body = await tools.ok("import_eagle_project", board_file=str(board), run_erc=False)
    assert body["outcome"]["status"] == "partial"
    assert [f["item"] for f in body["outcome"]["failed_items"]] == ["board"]
    assert body["library_table"]["action"] == "entry_added"
    names = [r.value_of("name") for r in parse_file(out / "sym-lib-table").root.find_all("lib")]
    assert names == ["Other", "eagle_import"]
    assert (out / "demo.kicad_pro").exists()
    assert not (out / "demo.kicad_pcb").exists()

    # Both halves broken: nothing is written.
    broken = tmp_path / "b"
    broken.mkdir()
    (broken / "x.brd").write_text("<?xml version='1.0'?><eagle><drawing>")
    (broken / "x.sch").write_text("<?xml version='1.0'?><eagle><drawing>")
    error = await tools.fail("import_eagle_project", board_file=str(broken / "x.brd"))
    assert error["kind"] == "external_tool_failed"
    assert not (broken / "x").exists()


async def test_scn_sc_prj_044(tools: Tools, tmp_path: Path) -> None:
    board = write_eagle(tmp_path / "e")
    args = {"board_file": str(board), "run_erc": False}
    await tools.ok("import_eagle_project", **args)
    error = await tools.fail("import_eagle_project", **args)
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    named = await tools.ok("import_eagle_project", **args, project_name="my board")
    assert named["project"]["name"] == "my_board"
    assert (tmp_path / "e" / "my_board" / "my_board.kicad_pro").exists()
    again = await tools.ok("import_eagle_project", **args, overwrite=True)
    assert again["library_table"]["action"] == "unchanged"


async def test_table_conflict_and_errors(tools: Tools, tmp_path: Path) -> None:
    board = write_eagle(tmp_path / "e")
    out = tmp_path / "e" / "demo"
    out.mkdir()
    (out / "sym-lib-table").write_text(
        '(sym_lib_table (version 7)\n  (lib (name "eagle_import")(type "KiCad")'
        '(uri "/elsewhere.kicad_sym")(options "")(descr ""))\n)\n'
    )
    error = await tools.fail("import_eagle_project", board_file=str(board))
    assert error["reason"] == "library_table_entry_exists"
    assert not (out / "demo.kicad_sch").exists()
    error = await tools.fail("import_eagle_project", board_file=str(tmp_path / "none.brd"))
    assert error["kind"] == "not_found"
    old = tmp_path / "old.brd"
    old.write_bytes(b"\x10\x80binary eagle 5")
    error = await tools.fail("import_eagle_project", board_file=str(old))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "not_eagle_xml")
    error = await tools.fail("import_board", input_file=str(board), format="allegro")
    assert (error["kind"], error["field"]) == ("invalid_argument", "format")
    error = await tools.fail("import_board", input_file=str(tmp_path / "none.brd"))
    assert error["kind"] == "not_found"


def test_sample_is_well_formed() -> None:
    assert SCHEMATIC.count("<sheet>") == 2
