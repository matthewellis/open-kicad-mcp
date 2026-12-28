# SPDX-License-Identifier: Apache-2.0
"""copy_schematic_items."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools

Json = dict[str, Any]


def divider(folder: Path, major: int = 10, *, twice: bool = True) -> tuple[Design, Path]:
    """R1 on the root with a labelled wire, and a child sheet ch that the root uses twice."""
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.wire((50.8, 54.61), (50.8, 60.96))
    design.root.label("MID", (50.8, 60.96))
    child = design.sheet("ch.kicad_sch")
    child.symbol("R", ["R10", "R11"] if twice else "R10", (101.6, 50.8))
    design.root.box("A", child, (127, 25.4))
    if twice:
        design.root.box("B", child, (127, 76.2), page="3")
    return design, design.write()


def symbols(path: Path) -> dict[str, Any]:
    root = parse(path.read_bytes()).root
    return {node_property(s, "Reference"): s for s in root.find_all("symbol")}


def entries(symbol: Any) -> list[tuple[str, str]]:
    return [
        (path.get(0), path.value_of("reference"))
        for project in symbol.find("instances").find_all("project")
        for path in project.find_all("path")
    ]


async def test_copy_on_the_same_sheet(tools: Tools, tmp_path: Path) -> None:
    _, root = divider(tmp_path / "p")
    wire = parse(root.read_bytes()).root.find("wire").value_of("uuid")  # type: ignore[union-attr]
    body = await tools.ok(
        "copy_schematic_items",
        schematic=str(root),
        references=["R1"],
        uuids=[wire],
        dx=25.4,
        dy=0.5,
    )
    assert body["offset"] == {"dx": 25.4, "dy": 0}
    assert "offset_snapped" in [w["code"] for w in body["warnings"]]
    kinds = sorted(c["kind"] for c in body["created"])
    assert kinds == ["symbol", "wire"]
    new = next(c for c in body["created"] if c["kind"] == "symbol")
    assert new["reference"] == "R?"
    assert body["uuid_map"][wire] != wire
    placed = symbols(root)["R?"]
    assert placed.find("at").atoms()[0].value == "76.2"
    assert placed.value_of("uuid") == new["uuid"]


async def test_increment_and_region(tools: Tools, tmp_path: Path) -> None:
    _, root = divider(tmp_path / "p")
    region = {"x1": 40, "y1": 40, "x2": 60, "y2": 62}
    body = await tools.ok(
        "copy_schematic_items",
        schematic=str(root),
        region=region,
        dx=0,
        dy=50.8,
        annotation="increment",
    )
    kinds = sorted(c["kind"] for c in body["created"])
    assert kinds == ["label", "symbol", "wire"]
    assert next(c for c in body["created"] if c["kind"] == "symbol")["reference"] == "R2"


async def test_scn_sc_inv_sch_016_copy_to_a_reused_sheet(tools: Tools, tmp_path: Path) -> None:
    _, root = divider(tmp_path / "p")
    child = tmp_path / "p" / "ch.kicad_sch"
    wire = parse(root.read_bytes()).root.find("wire").value_of("uuid")  # type: ignore[union-attr]
    args = {
        "schematic": str(root),
        "references": ["R1"],
        "uuids": [wire],
        "target": str(child),
        "dx": 0,
        "dy": 25.4,
    }
    before = child.read_bytes()
    error = await tools.fail("copy_schematic_items", **args, annotation="keep")
    assert (error["kind"], error["reason"]) == ("conflict", "reference_in_use")
    assert child.read_bytes() == before
    body = await tools.ok("copy_schematic_items", **args, annotation="increment")
    assert body["schematic"] == str(child)
    new = symbols(child)["R2"]
    assert [r for _, r in entries(new)] == ["R2", "R3"]
    assert {c["uuid"] for c in body["created"]}.isdisjoint(body["uuid_map"].keys())


async def test_dry_run_and_errors(tools: Tools, tmp_path: Path) -> None:
    _, root = divider(tmp_path / "p")
    before = root.read_bytes()
    body = await tools.ok(
        "copy_schematic_items", schematic=str(root), references=["R1"], dx=0, dy=25.4, dry_run=True
    )
    assert body["changed"] is False
    assert len(body["created"]) == 1
    assert root.read_bytes() == before
    error = await tools.fail("copy_schematic_items", schematic=str(root), dx=0, dy=0)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "empty_selection")
    error = await tools.fail(
        "copy_schematic_items", schematic=str(root), references=["R9"], dx=0, dy=0
    )
    assert error["kind"] == "not_found"
    # The label lands on the wire of another net.
    design = Design(tmp_path / "q")
    design.root.wire((50.8, 50.8), (76.2, 50.8))
    design.root.label("A", (50.8, 50.8))
    design.root.wire((50.8, 76.2), (76.2, 76.2))
    label = design.root.label("B", (50.8, 76.2))
    other = design.write()
    error = await tools.fail(
        "copy_schematic_items", schematic=str(other), uuids=[label], dx=12.7, dy=-25.4
    )
    assert error["kind"] == "plan_blocked"


async def test_definition_conflict(tools: Tools, tmp_path: Path) -> None:
    _, root = divider(tmp_path / "p")
    child = tmp_path / "p" / "ch.kicad_sch"
    text = child.read_text().replace('(property "Value" "R"', '(property "Value" "Other"', 1)
    child.write_text(text)
    error = await tools.fail(
        "copy_schematic_items",
        schematic=str(root),
        references=["R1"],
        target=str(child),
        dx=0,
        dy=25.4,
        annotation="increment",
    )
    assert (error["kind"], error["reason"]) == ("conflict", "lib_symbol_conflict")


async def test_sheet_boxes(tools: Tools, tmp_path: Path) -> None:
    _, root = divider(tmp_path / "p", twice=False)
    child = tmp_path / "p" / "ch.kicad_sch"
    box = parse(root.read_bytes()).root.find("sheet").value_of("uuid")  # type: ignore[union-attr]
    error = await tools.fail(
        "copy_schematic_items", schematic=str(root), uuids=[box], target=str(child), dx=0, dy=0
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "recursive_sheet")
    body = await tools.ok("copy_schematic_items", schematic=str(root), uuids=[box], dx=0, dy=50.8)
    assert [c["kind"] for c in body["created"]] == ["sheet"]
    assert str(child) in body["revisions"]
    names = [node_property(s, "Sheetname") for s in parse(root.read_bytes()).root.find_all("sheet")]
    assert names == ["A", "A_1"]
    # The new use gets the lowest free number.
    assert [r for _, r in entries(symbols(child)["R10"])] == ["R10", "R2"]


@pytest.mark.kicad
async def test_copies_in_kicad(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-INV-SCH-016: the netlist gains the copies, in both uses of the target."""
    _, root = divider(tmp_path / "p", kicad_tools.major)
    child = tmp_path / "p" / "ch.kicad_sch"
    wire = parse(root.read_bytes()).root.find("wire").value_of("uuid")  # type: ignore[union-attr]
    box = parse(root.read_bytes()).root.find("sheet").value_of("uuid")  # type: ignore[union-attr]
    await kicad_tools.ok(
        "copy_schematic_items",
        schematic=str(root),
        references=["R1"],
        uuids=[wire],
        target=str(child),
        dx=0,
        dy=25.4,
        annotation="increment",
    )
    await kicad_tools.ok("copy_schematic_items", schematic=str(root), uuids=[box], dx=0, dy=101.6)
    runner = CliRunner(str(kicad_tools.server.settings.kicad_cli), timeout_s=90)
    netlist = await export_netlist(runner, root)
    found = sorted(p.reference for p in netlist.components)
    assert found == ["R1", "R10", "R11", "R2", "R3", "R4", "R5"]


@pytest.mark.kicad
async def test_copied_wiring_connects(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """A copy of a part with its wire and label joins the label's net."""
    _, root = divider(tmp_path / "p", kicad_tools.major)
    region = {"x1": 40, "y1": 40, "x2": 60, "y2": 62}
    await kicad_tools.ok(
        "copy_schematic_items",
        schematic=str(root),
        region=region,
        dx=25.4,
        dy=0,
        annotation="increment",
    )
    runner = CliRunner(str(kicad_tools.server.settings.kicad_cli), timeout_s=90)
    netlist = await export_netlist(runner, root)
    mid = next(n for n in netlist.nets if n.name == "/MID")
    assert sorted(f"{n.reference}.{n.pin}" for n in mid.nodes) == ["R1.2", "R2.2"]


async def test_copy_into_a_kicad_9_sheet(tools: Tools, tmp_path: Path) -> None:
    """A KiCad 10 project that still has a sheet in the KiCad 9 format."""
    _, root = divider(tmp_path / "p")
    child = tmp_path / "p" / "ch.kicad_sch"
    child.write_text(child.read_text().replace("(version 20260306)", "(version 20250114)", 1))
    before = child.read_bytes()
    error = await tools.fail(
        "copy_schematic_items",
        schematic=str(root),
        references=["R1"],
        target=str(child),
        dx=0,
        dy=0,
    )
    assert (error["kind"], error["capability"]) == (
        "unsupported_capability",
        "fmt_schematic_version",
    )
    assert error["required_version"] == "10.0"
    assert child.read_bytes() == before
