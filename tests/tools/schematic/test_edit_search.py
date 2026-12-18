# SPDX-License-Identifier: Apache-2.0
"""Finding and replacing text."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import exported, read, refused

SEARCH = "search_schematic"
REPLACE = "replace_schematic_text"


async def hierarchy(tools: Tools, folder: Path, major: int = 10) -> tuple[Path, Path, str]:
    """A root that uses ch.kicad_sch twice; the child has R1 and R2 with a wire between."""
    design = Design(folder, major=major)
    child = design.sheet("ch.kicad_sch")
    child.symbol("R", ["R1", "R3"], (50.8, 50.8), value="10k")
    child.symbol("R", ["R2", "R4"], (50.8, 76.2), value="4k7")
    wire = child.wire((50.8, 54.61), (50.8, 72.39))
    design.root.box("A", child, (101.6, 50.8), page="2")
    design.root.box("B", child, (139.7, 50.8), page="3")
    root = design.write()
    await tools.ok(
        "set_schematic_component_property",
        schematic=str(child.path),
        reference="R1",
        name="MPN",
        value="RC0603",
    )
    return root, child.path, wire


async def test_scn_inv_sch_014(tools: Tools, tmp_path: Path) -> None:
    root, child, wire = await hierarchy(tools, tmp_path)

    async def find(**more: Any) -> list[dict[str, Any]]:
        body = await tools.ok(SEARCH, schematic=str(child), **more)
        assert body["total"] == len(body["matches"])
        return list(body["matches"])

    values = await find(query="10k", scope="hierarchy", **{"in": ["values"]})
    assert [(m["field"], m["sheet_instance_path"]) for m in values] == [
        ("Value", "/A/"),
        ("Value", "/B/"),
    ]
    assert values[0]["schematic"] == str(child)
    assert await find(query="RC06") == []
    hidden = await find(query="RC06", **{"in": ["hidden_fields"]})
    assert [(m["reference"], m["field"], m["text"]) for m in hidden] == [("R1", "MPN", "RC0603")]
    found = await find(query=r"^R\d+$", regex=True, scope="hierarchy", **{"in": ["references"]})
    assert sorted(m["text"] for m in found) == ["R1", "R2", "R3", "R4"]
    (copied,) = await find(uuids=[wire], include_text=True)
    assert copied["sexpr"].startswith("(wire (pts (xy 50.8 54.61)")
    assert copied["bbox"] == {"x1": 50.8, "y1": 54.61, "x2": 50.8, "y2": 72.39}
    picked = await find(region={"x1": 40, "y1": 40, "x2": 60, "y2": 60})
    # A designator differs in each use of the sheet.
    assert [(m["kind"], m["text"], m["sheet_instance_path"]) for m in picked] == [
        ("symbol", "R1", "/A/"),
        ("symbol", "R3", "/B/"),
    ]
    assert await find(region={"x1": 40, "y1": 40, "x2": 60, "y2": 60}, query="R2") == []
    sheets = await tools.ok(SEARCH, schematic=str(root), query="b", whole_word=True)
    assert [(m["kind"], m["text"]) for m in sheets["matches"]] == [("sheet", "B")]
    pins = await find(query="2", match_case=True, **{"in": ["pins"]})
    assert {(m["reference"], m["field"]) for m in pins} == {("R1", "number"), ("R2", "number")}
    limited = await tools.ok(SEARCH, schematic=str(child), query="R", limit=1)
    assert (len(limited["matches"]), limited["truncated"]) == (1, True)
    for wrong in (
        {},
        {"query": "(", "regex": True},
        {"region": {"x1": 0, "y1": 0, "x2": 1, "y2": 1}, "scope": "hierarchy"},
        {"query": "x", "in": ["nope"]},
    ):
        assert (await tools.fail(SEARCH, schematic=str(child), **wrong))["kind"] == (
            "invalid_argument"
        )


def divider(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    root = design.root
    root.symbol("R", "R1", (50.8, 50.8), value="10k")
    root.symbol("R", "R2", (50.8, 76.2), value="10k")
    root.wire((50.8, 54.61), (50.8, 72.39))
    root.label("MID", (50.8, 63.5))
    root.wire((76.2, 50.8), (88.9, 50.8))
    root.label("OUT", (76.2, 50.8))
    root.wire((76.2, 88.9), (88.9, 88.9))
    root.glabel("G1", (88.9, 88.9))
    design.root.wire((50.8, 46.99), (63.5, 46.99))
    design.root.glabel("G2", (63.5, 46.99))
    return design.write()


async def test_scn_inv_sch_015(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    before = path.read_bytes()
    plan = await tools.ok(REPLACE, schematic=str(path), query="10k", replacement="4k7")
    assert path.read_bytes() == before
    assert [(e["reference"], e["field"], e["before"], e["after"]) for e in plan["plan"]] == [
        (None, "Value", "10k", "4k7"),
        (None, "Value", "10k", "4k7"),
    ]
    assert plan["dry_run"]
    assert plan["applied"] == 0
    error = await tools.fail(
        REPLACE,
        schematic=str(path),
        query="10k",
        replacement="4k7",
        dry_run=False,
        expected_plan_revision="p1:old",
    )
    assert error["kind"] == "stale_target"
    done = await tools.ok(
        REPLACE,
        schematic=str(path),
        query="10k",
        replacement="4k7",
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (done["applied"], done["changed"]) == (2, True)
    values = {s.stored_reference: s.stored_value for s in SheetGraph(read(path)).symbols}
    assert values == {"R1": "4k7", "R2": "4k7"}
    label: dict[str, Any] = {"query": "MID", "replacement": "OUT", "in": ["labels"]}
    error = await refused(tools, path, REPLACE, **label)
    assert (error["reason"], error["reasons"][0]["nets"]) == ("net_merge", ["MID", "OUT"])


async def test_replace_with_groups_and_globals(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    regex: dict[str, Any] = {
        "query": r"R(\d)",
        "replacement": r"Q\1",
        "regex": True,
        "match_case": True,
        "in": ["references"],
    }
    plan = await tools.ok(REPLACE, schematic=str(path), **regex)
    assert sorted(e["after"] for e in plan["plan"]) == ["Q1", "Q2"]
    clash: dict[str, Any] = {"query": "R2", "replacement": "R1", "in": ["references"]}
    error = await tools.fail(REPLACE, schematic=str(path), **clash)
    assert (error["kind"], error["reason"]) == ("conflict", "reference_in_use")
    globals_: dict[str, Any] = {"query": "G1", "replacement": "G2", "in": ["labels"]}
    error = await tools.fail(REPLACE, schematic=str(path), **globals_)
    assert error["reason"] == "net_merge"
    error = await tools.fail(
        REPLACE, schematic=str(path), query="MID", replacement="", **{"in": ["labels"]}
    )
    assert error["reason"] == "empty_text"
    error = await tools.fail(
        REPLACE, schematic=str(path), query="MID", replacement="X", dry_run=False
    )
    assert error["kind"] == "invalid_argument"


async def test_replace_across_a_hierarchy(tools: Tools, tmp_path: Path) -> None:
    root, child, _ = await hierarchy(tools, tmp_path)
    args: dict[str, Any] = {"query": "R3", "replacement": "R9", "in": ["references"]}
    plan = await tools.ok(REPLACE, schematic=str(root), scope="hierarchy", **args)
    (entry,) = plan["plan"]
    assert (entry["schematic"], entry["sheet_instance_path"]) == (str(child), "/B/")
    await tools.ok(
        REPLACE,
        schematic=str(root),
        scope="hierarchy",
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
        **args,
    )
    found = await tools.ok(SEARCH, schematic=str(child), scope="hierarchy", query="R9")
    assert [m["sheet_instance_path"] for m in found["matches"]] == ["/B/"]


@pytest.mark.kicad
async def test_kicad_reads_the_replacements(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = divider(tmp_path, major=kicad_tools.major)
    args: dict[str, Any] = {"query": "10k", "replacement": "4k7", "in": ["values"]}
    plan = await kicad_tools.ok(REPLACE, schematic=str(path), **args)
    await kicad_tools.ok(
        REPLACE,
        schematic=str(path),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
        **args,
    )
    assert "4k7" in await exported(kicad_tools, path, "bom")
    nets = await kicad_tools.ok(SEARCH, schematic=str(path), query="mid", **{"in": ["nets"]})
    assert [m["text"] for m in nets["matches"]] == ["/MID"]
