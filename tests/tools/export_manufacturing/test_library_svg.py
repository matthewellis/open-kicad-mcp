# SPDX-License-Identifier: Apache-2.0
"""export_library_svg, and the schematic plots that give one file per page."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree

import pytest

from open_kicad_mcp.kicad.sexpr import Node, build
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.png import read_png

from .conftest import KiCadTools
from .fixtures import edit, write_hierarchy
from .test_board_plots import names, tree


def _hide_pin(root: Node) -> None:
    """Pin 2 of R is hidden, and R gets a second unit."""
    part = next(s for s in root.find_all("symbol") if s.get(0) == "R")
    unit = next(s for s in part.find_all("symbol") if s.get(0) == "R_1_1")
    second = unit.copy()
    second.set(0, "R_2_1")
    for pin in list(second.find_all("pin")):
        number = pin.find("number")
        assert number is not None
        number.set(0, f"{number.get(0)}7")
    part.insert_before(next(part.find_all("embedded_fonts")), second)
    pin = list(unit.find_all("pin"))[1]
    pin.insert_before(next(pin.find_all("name")), build("hide", True))


@pytest.mark.kicad
async def test_scn_sc_inv_exp_001(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    edit(project.symbol_library, _hide_pin)
    before = tree(project.folder)
    args = {"kind": "symbol", "library": str(project.symbol_library), "items": ["R"]}
    sizes: list[int] = []
    for hidden in (False, True):
        folder = tmp_path / f"svg-{hidden}"
        done = await tools.ok(
            "export_library_svg", **args, output=str(folder), include_hidden_pins=hidden
        )
        (item,) = done["items"]
        assert names(item["files"]) == ["R_unit1.svg", "R_unit2.svg"]
        for file in item["files"]:
            assert ElementTree.parse(file).getroot().tag.endswith("svg")
        sizes.append((folder / "R_unit1.svg").stat().st_size)
    assert sizes[0] < sizes[1]
    done = await tools.ok("export_library_svg", **args, output=str(tmp_path / "png"), format="png")
    assert {Path(f).suffix for f in done["items"][0]["files"]} == {".png"}
    assert read_png(Path(done["items"][0]["files"][0]).read_bytes()).width == 1024
    assert tree(project.folder) == before


@pytest.mark.kicad
async def test_scn_sc_inv_exp_002(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    library, output = str(project.footprint_library), tmp_path / "out"
    args = {"kind": "footprint", "library": library, "output": str(output)}
    done = await tools.ok(
        "export_library_svg", **args, items=["R_0805"], layers=["F.Cu", "F.SilkS"]
    )
    assert [p.name for p in output.iterdir()] == ["R_0805.svg"]
    error = await tools.fail("export_library_svg", **args, items=["R_0806"])
    assert (error["kind"], error["what"]) == ("not_found", "footprint")
    assert "R_0805" in error["suggestions"]
    assert len(list(output.iterdir())) == 1
    done = await tools.ok("export_library_svg", **args)
    assert {i["name"] for i in done["items"]} == {"R_0805", "Conn_01x03"}
    assert done["skipped"] == []
    # By nickname, through the table of the project.
    nickname = project.footprint_library.stem
    done = await tools.ok(
        "export_library_svg",
        kind="footprint",
        library=nickname,
        project=str(project.project),
        output=str(tmp_path / "again"),
    )
    assert len(done["items"]) == 2


@pytest.mark.kicad
async def test_library_options_that_do_not_fit(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    symbols = {"kind": "symbol", "library": str(project.symbol_library)}
    out = str(tmp_path / "o")
    error = await tools.fail("export_library_svg", **symbols, output=out, layers=["F.Cu"])
    assert (error["kind"], error["field"]) == ("invalid_argument", "layers")
    footprints = {"kind": "footprint", "library": str(project.footprint_library)}
    error = await tools.fail("export_library_svg", **footprints, output=out, layers=["Nope"])
    assert error["reason"] == "unknown_layer"
    error = await tools.fail("export_library_svg", **footprints, output=footprints["library"])
    assert error["kind"] == "invalid_argument"
    error = await tools.fail("export_library_svg", **symbols | footprints, output=out, items=[])
    assert error["kind"] == "invalid_argument"
    assert not Path(out).exists()


@pytest.mark.kicad
async def test_a_symbol_folder(tools: KiCadTools, tmp_path: Path) -> None:
    """KiCad 9 cannot read a .kicad_symdir itself."""
    project = write_divider_project(tmp_path / "p", major=tools.major)
    folder = tmp_path / "lib.kicad_symdir"
    folder.mkdir()
    for name in ("R", "Conn_01x03"):
        file = folder / f"{name}.kicad_sym"
        file.write_bytes(project.symbol_library.read_bytes())

        def keep(root: Node, name: str = name) -> None:
            for part in list(root.find_all("symbol")):
                if part.get(0) != name:
                    root.remove(part)

        edit(file, keep)
    done = await tools.ok(
        "export_library_svg", kind="symbol", library=str(folder), output=str(tmp_path / "o")
    )
    assert {i["name"] for i in done["items"]} == {"R", "Conn_01x03"}


@pytest.mark.kicad
async def test_scn_sc_exp_035(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_hierarchy(tmp_path / "p", major=tools.major)
    starts = {"dxf": (b"999", b"  0", b"0"), "ps": (b"%!PS",), "hpgl": (b"PU", b"IN", b"IP")}
    for kind, start in starts.items():
        args = {"schematic": str(project.schematic), "output": str(tmp_path / kind)}
        if kind == "hpgl" and tools.major >= 10:
            error = await tools.fail("export_schematic_hpgl", **args)
            assert error["capability"] == "sch_export_hpgl"
            assert not (tmp_path / kind).exists()
            continue
        done = await tools.ok(f"export_schematic_{kind}", **args)
        assert len(done["pages"]) == len(done["files"]) == 4
        assert len({p["sheet_path"] for p in done["pages"]}) == 4
        assert all(Path(p["file"]).read_bytes().startswith(start) for p in done["pages"])
        one = {**args, "output": str(tmp_path / f"{kind}-2"), "pages": ["2"]}
        done = await tools.ok(f"export_schematic_{kind}", **one)
        assert [p["page"] for p in done["pages"]] == ["2"]
        assert len(list((tmp_path / f"{kind}-2").iterdir())) == 1


async def test_library_not_found(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=tmp_path / "none")
    missing = {"kind": "symbol", "library": str(tmp_path / "x.kicad_sym")}
    error = await tools.fail("export_library_svg", **missing, output=str(tmp_path / "o"))
    assert error["reason"] == "kicad_cli_not_found"
