# SPDX-License-Identifier: Apache-2.0
"""export_bom scenarios."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.tools.export_manufacturing.bom import (
    _Delimiters,  # pyright: ignore[reportPrivateUsage]
    count_references,
    read_rows,
)
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .conftest import KiCadTools
from .fixtures import add_resistor, edit, edit_project, symbol, write_variant_project


def write_parts(folder: Path, major: int = 10) -> FixtureProject:
    """R1 and R3 to R5 are 10k, R2 is 4k7. R6 is not in the BOM and R7 is not populated."""
    project = write_divider_project(folder, major=major, name="demo")

    def change(root: Node) -> None:
        for number in range(3, 8):
            add_resistor(root, "demo", f"R{number}", 25.4 * number, 152.4)
        symbol(root, "R6").set_child("in_bom", False)
        symbol(root, "R7").set_child("dnp", True)

    edit(project.schematic, change)
    return project


def rows(path: Path) -> list[list[str]]:
    return list(csv.reader(path.read_text("utf-8").splitlines()))


def test_read_rows_and_count_references() -> None:
    assert read_rows('"a","b ""x"", c"\r\n"1",""\n', ",", '"') == [["a", 'b "x", c'], ["1", ""]]
    assert read_rows("'a;';'b'\n", ";", "'") == [["a;", "b"]]
    assert read_rows('"a"||"two\nlines"\n', "||", '"') == [["a", "two\nlines"]]
    assert read_rows("a\tb\n\n", "\t", "") == [["a", "b"]]
    marks = _Delimiters()
    for cell, count in (("R1,R3-R5", 4), ("", 0), ("J1", 1), ("X-1,X-2", 2), ("R1, R2", 2)):
        assert count_references(cell, marks) == count
    assert count_references("R1-R3 R7", _Delimiters(reference=" ", range="")) == 2


@pytest.mark.kicad
async def test_scn_sc_exp_017(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_parts(tmp_path / "p", tools.major), tmp_path / "new/bom.csv"
    result = await tools.ok(
        "export_bom",
        schematic=str(project.schematic),
        output=str(output),
        fields=["Reference", "Value", "${QUANTITY}"],
        group_by=["Value"],
    )
    written = rows(output)
    assert written[0] == result["columns"]
    assert len(written[0]) == 3
    assert written[1:] == [["J1", "IN_OUT", "1"], ["R1,R3-R5", "10k", "4"], ["R2", "4k7", "1"]]
    assert result["row_count"] == 3
    assert result["designator_count"] == 6
    assert result["files"] == [{"path": str(output.resolve()), "bytes": output.stat().st_size}]
    assert result["source"]["kind"] == "schematic"
    run = result["kicad_cli"]
    assert run["exit_code"] == 0
    assert run["argv"][-1] == str(project.schematic.resolve())
    error = await tools.fail(
        "export_bom", schematic=str(project.schematic), output=str(output), format="xml"
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "format")


@pytest.mark.kicad
async def test_scn_sc_exp_018(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_parts(tmp_path / "p", tools.major), tmp_path / "bom.csv"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}
    await tools.ok(
        "export_bom", **args, group_by=["Value"], ref_range_delimiter="", exclude_dnp=False
    )
    cells = {r[1]: r[0] for r in rows(output)}
    assert cells["10k"] == "R1,R3,R4,R5,R7"


@pytest.mark.kicad
async def test_presets_and_delimiters(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_parts(tmp_path / "p", tools.major), tmp_path / "bom.csv"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}

    def column(name: str) -> dict[str, Any]:
        return {"name": name, "label": f"My {name}", "show": True, "group_by": name == "Value"}

    preset = {
        "name": "mine",
        "fields_ordered": [column("Value"), column("Reference")],
        "filter_string": "",
        "group_symbols": True,
        "exclude_dnp": False,
        "include_excluded_from_bom": False,
        "sort_field": "Reference",
        "sort_asc": False,
    }
    edit_project(project, lambda d: d["schematic"].update(bom_presets=[preset]))
    for name in ("CSV", "TSV", "Semicolons"):
        result = await tools.ok("export_bom", **args, preset="mine", format_preset=name)
        assert result["columns"] == ["My Value", "My Reference"], name
        # its exclude_dnp wins
        assert result["row_count"] == 3, name
        assert result["designator_count"] == 7, name
    result = await tools.ok("export_bom", **args, string_delimiter="", field_delimiter="|")
    assert result["columns"][:2] == ["Refs", "Value"]
    assert result["designator_count"] == 6
    before = output.read_bytes()
    error = await tools.fail("export_bom", **args, preset="unknown")
    assert error["kind"] == "external_tool_failed"
    assert output.read_bytes() == before


@pytest.mark.kicad
async def test_options_that_kicad_cli_breaks_are_refused(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_parts(tmp_path / "p", tools.major), tmp_path / "bom.csv"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}
    error = await tools.fail("export_bom", **args, sort_ascending=False)
    assert error["kind"] == "unsupported_capability"
    assert not output.exists()
    if tools.major == 9:
        result = await tools.ok("export_bom", **args, include_excluded_from_bom=True)
        assert "R6" in [r[0] for r in rows(output)]
        assert result["row_count"] == 7
    else:
        error = await tools.fail("export_bom", **args, include_excluded_from_bom=True)
        assert error["kind"] == "unsupported_capability"


@pytest.mark.kicad
async def test_scn_sc_exp_019(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_variant_project(tmp_path / "p"), tmp_path / "bom.csv"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}
    for name in ("Pro", "-x"):
        error = await tools.fail("export_bom", **args, variant=name)
        assert error["kind"] == "invalid_argument"
        assert error["registered"] == ["Lite"]
    if tools.major == 9:
        error = await tools.fail("export_bom", **args, variant="Lite")
        assert (error["capability"], error["required_version"]) == ("cli_variant", "10")
        return
    named = {**args, "output": str(tmp_path / "bom-${VARIANT}.csv")}
    result = await tools.ok("export_bom", **named, variant="Lite")
    assert result["variant"] == "Lite"
    assert result["output"].endswith("bom-Lite.csv")
    assert [r[0] for r in rows(Path(result["output"]))[1:]] == ["J1", "R2"]
    await tools.ok("export_bom", **args)
    assert [r[0] for r in rows(output)[1:]] == ["J1", "R1", "R2"]

    def spoil(root: Node) -> None:
        clause = next(n for n in symbol(root, "R1").walk() if n.head == "variant")
        clause.append(build("zork", sym("yes")))

    edit(project.schematic, spoil)
    error = await tools.fail("export_bom", **args, variant="Lite")
    assert error["kind"] == "plan_blocked"
    assert "zork" in error["reasons"][0]


async def test_scn_sc_exp_020(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    project = write_divider_project(tmp_path / "p")
    link, old = tmp_path / "link.csv", tmp_path / "old.csv"
    link.symlink_to(project.schematic)
    old.write_text("old")
    files = (project.project, project.schematic, old)
    before = [p.read_bytes() for p in files]
    args = {"schematic": str(project.schematic)}
    for output in (project.project, link):
        error = await tools.fail("export_bom", **args, output=str(output))
        assert error["reason"] == "output_is_design_file"
    error = await tools.fail("export_bom", **args, output=str(old), overwrite=False)
    assert (error["kind"], error["reason"]) == ("conflict", "output_exists")
    assert [p.read_bytes() for p in files] == before


async def test_scn_sc_exp_021(tmp_path: Path) -> None:
    # No kicad-cli is needed: the saved board is read directly.
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    project = write_divider_project(tmp_path / "p")

    def change(root: Node) -> None:
        r1, r2, j1 = root.find_all("footprint")
        for prop in r2.find_all("property"):
            if prop.get(0) == "Value":
                prop.set(1, "10k")
        for name in ("H1", "FID1"):
            extra = j1.copy()
            next(extra.find_all("property")).set(1, name)
            attributes = extra.find("attr")
            assert attributes is not None
            attributes.insert(len(attributes.children), sym("exclude_from_bom"))
            root.append(extra)
        r1.set_child("layer", "B.Cu")

    edit(project.board, change)
    output = tmp_path / "bom"
    args: dict[str, Any] = {"source": "board", "board": str(project.board), "output": str(output)}
    result = await tools.ok("export_bom", **args)
    assert rows(output) == [
        ["Value", "Footprint", "Quantity", "References"],
        ["IN_OUT", "okm_fixture:Conn_01x03", "1", "J1"],
        ["10k", "okm_fixture:R_0805", "2", "R1, R2"],
    ]
    assert result["excluded_from_bom"] == ["FID1", "H1"]
    assert result["designator_count"] == 3
    await tools.ok("export_bom", **args, group_by_value=False, format="json")
    body = json.loads(output.read_bytes())["rows"]
    assert body[1] == {
        "Reference": "R1", "Value": "10k", "Footprint": "okm_fixture:R_0805", "Side": "back",
    }  # fmt: skip
    assert len(body) == 3


async def test_options_that_do_not_fit(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    project = write_divider_project(tmp_path / "p")
    board = {"source": "board", "board": str(project.board), "output": str(tmp_path / "b")}
    schematic = {"schematic": str(project.schematic), "output": str(tmp_path / "b")}
    for args, field in (
        ({**board, "variant": "Lite"}, "variant"),
        ({**schematic, "group_by_value": False}, "group_by_value"),
        ({**schematic, "format": "json"}, "format"),
        ({**schematic, "fields": ["a", "b"], "labels": ["a"]}, "labels"),
        ({"output": str(tmp_path / "b")}, "schematic"),
    ):
        error = await tools.fail("export_bom", **args)
        assert (error["kind"], error["field"]) == ("invalid_argument", field)
