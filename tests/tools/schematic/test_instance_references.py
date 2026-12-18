# SPDX-License-Identifier: Apache-2.0
"""A designator for one use of a sheet that the design uses twice."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.sexpr import Node
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import broken_rules, netlist, read, refused

EDIT = "edit_schematic_component"


def channels(folder: Path, major: int = 10) -> tuple[Design, Path]:
    """The root uses ch.kicad_sch twice, as /A/ and /B/. Each use has R, C and a two-unit U."""
    design = Design(folder, major=major)
    child = design.sheet("ch.kicad_sch")
    child.symbol("R", ("R1", "R2"), (50.8, 50.8))
    child.symbol("C", ("C1", "C2"), (76.2, 50.8))
    child.symbol("OPAMP2", ("U1", "U2"), (101.6, 50.8), unit=1)
    child.symbol("OPAMP2", ("U1", "U2"), (152.4, 50.8), unit=2)
    for i, name in enumerate("AB"):
        design.root.box(name, child, (25.4, 25.4 + 50.8 * i), page=str(i + 2))
    design.write()
    return design, child.path


def entries(sheet: Node) -> dict[tuple[str, str], str]:
    """(Reference field, path) -> the designator stored for that use, for every unit."""
    found: dict[tuple[str, str], str] = {}
    for symbol in sheet.find_all("symbol"):
        key = f"{node_property(symbol, 'Reference')}.{symbol.value_of('unit')}"
        instances = symbol.find("instances")
        assert instances is not None
        for project in instances.find_all("project"):
            for path in project.find_all("path"):
                found[key, path.get(0) or ""] = path.value_of("reference") or ""
    return found


async def test_rename_in_one_use_of_a_shared_sheet(tools: Tools, tmp_path: Path) -> None:
    design, child = channels(tmp_path / "p")
    first, second = design.paths()["ch.kicad_sch"]

    # The readable path names the second use; only its entry changes, and the field stays.
    body = await tools.ok(
        EDIT, schematic=str(child), reference="R2", new_reference="R12", sheet_instance_path="/B/"
    )
    assert body["reference"] == "R1"
    assert {i["path"]: i["reference"] for i in body["units"][0]["instances"]} == {
        first: "R1",
        second: "R12",
    }
    assert body["changes"] == [{"field": "Reference", "action": "set", "units": 1}]
    found = entries(read(child))
    assert found["R1.1", first] == "R1"
    assert found["R1.1", second] == "R12"

    # Both units of a package follow; the UUID path works too.
    body = await tools.ok(
        EDIT, schematic=str(child), reference="U2", new_reference="U12", sheet_instance_path=second
    )
    assert body["changes"] == [{"field": "Reference", "action": "set", "units": 2}]
    found = entries(read(child))
    assert found["U1.1", second] == found["U1.2", second] == "U12"
    assert found["U1.1", first] == found["U1.2", first] == "U1"

    # The first use is the one the Reference field shows, so the field follows it.
    body = await tools.ok(
        EDIT, schematic=str(child), reference="C1", new_reference="C11", sheet_instance_path=first
    )
    assert body["reference"] == "C11"
    found = entries(read(child))
    assert found["C11.1", first] == "C11"
    assert found["C11.1", second] == "C2"

    # Other changes still apply to the part in every use.
    body = await tools.ok(
        EDIT,
        schematic=str(child),
        reference="R12",
        new_reference="R22",
        sheet_instance_path="/B/",
        value="4k7",
    )
    assert body["fields"]["Value"] == "4k7"
    assert body["reference"] == "R1"


async def test_instance_reference_refusals(tools: Tools, tmp_path: Path) -> None:
    design, child = channels(tmp_path / "p")
    first, _ = design.paths()["ch.kicad_sch"]
    path = str(child)

    # Taken by another part, or by the same part in the other use.
    for new in ("C2", "R1"):
        error = await refused(
            tools, child, EDIT, reference="R2", new_reference=new, sheet_instance_path="/B/"
        )
        assert (error["kind"], error["reason"]) == ("conflict", "reference_in_use"), new
    error = await refused(
        tools, child, EDIT, reference="R1", new_reference="R5", sheet_instance_path="/B/"
    )
    assert (error["kind"], error["what"]) == ("not_found", "reference")
    assert "R2" in error["suggestions"]
    error = await refused(
        tools, child, EDIT, reference="R2", new_reference="R5", sheet_instance_path="/C/"
    )
    assert (error["kind"], error["what"]) == ("not_found", "sheet_instance_path")
    assert any(first in c for c in error["candidates"])
    error = await tools.fail(EDIT, schematic=path, reference="R1", sheet_instance_path="/A/")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "needs_new_reference")


async def test_renaming_every_use_warns(tools: Tools, tmp_path: Path) -> None:
    """Without sheet_instance_path the spec's rename writes every use, with a warning."""
    design, child = channels(tmp_path / "p")
    first, second = design.paths()["ch.kicad_sch"]
    body = await tools.ok(EDIT, schematic=str(child), reference="R1", new_reference="R7")
    found = entries(read(child))
    assert found["R7.1", first] == found["R7.1", second] == "R7"
    warning = next(w for w in body["warnings"] if w["code"] == "reference_shared_across_uses")
    assert "/A/" in warning["message"]
    assert "/B/" in warning["message"]
    assert "sheet_instance_path" in warning["message"]
    # A sheet used once gets no such warning.
    single = Design(tmp_path / "q")
    single.root.symbol("R", "R1", (50.8, 50.8))
    root = single.write()
    body = await tools.ok(EDIT, schematic=str(root), reference="R1", new_reference="R2")
    assert "reference_shared_across_uses" not in {w["code"] for w in body["warnings"]}


@pytest.mark.kicad
async def test_instance_references_reach_kicad(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    tools = kicad_tools
    """kicad-cli sees each use's own designator in the netlist and finds no duplicates."""
    design, child = channels(tmp_path / "p", tools.major)
    root = design.root.path
    for old, new in (("R2", "R12"), ("C2", "C12"), ("U2", "U12")):
        await tools.ok(
            EDIT, schematic=str(child), reference=old, new_reference=new, sheet_instance_path="/B/"
        )
    found = await netlist(tools, root)
    by_sheet = {(c.reference, c.sheet_path) for c in found.components}
    assert by_sheet == {
        ("R1", "/A/"),
        ("C1", "/A/"),
        ("U1", "/A/"),
        ("R12", "/B/"),
        ("C12", "/B/"),
        ("U12", "/B/"),
    }
    assert not {"duplicate_reference", "unannotated"} & await broken_rules(tools, root)

    # Giving the second use the first use's designator is refused before KiCad would see it.
    error = await tools.fail(
        EDIT, schematic=str(child), reference="R12", new_reference="R1", sheet_instance_path="/B/"
    )
    assert error["reason"] == "reference_in_use"
