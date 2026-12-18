# SPDX-License-Identifier: Apache-2.0
"""Annotation through the tool. The numbering itself is tested in tests/kicad."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import broken_rules, netlist, refused

ANNOTATE = "annotate_schematic"


def resistors(folder: Path, *parts: tuple[str, float]) -> Path:
    design = Design(folder)
    for reference, x in parts:
        design.root.symbol("R", reference, (x, 50.8))
    return design.write()


def pairs(body: dict[str, Any]) -> list[tuple[str, str]]:
    return [(a["from"], a["to"]) for a in body["assigned"]]


async def references(tools: Tools, path: Path) -> list[str]:
    body = await tools.ok("list_schematic_components", schematic=str(path))
    return [c["reference"] for c in body["components"]]


async def test_scn_sch_030(tools: Tools, tmp_path: Path) -> None:
    path = resistors(tmp_path, ("R1", 25.4), ("R?", 50.8))
    saved = path.read_bytes()
    plan = await tools.ok(ANNOTATE, schematic=str(path), dry_run=True)
    assert (pairs(plan), plan["written"]) == ([("R?", "R2")], False)
    assert (plan["outcome"]["source"], path.read_bytes()) == ("dry_run_plan", saved)
    body = await tools.ok(ANNOTATE, schematic=str(path))
    assert (body["written"], body["unannotated_before"], body["remaining_unannotated"]) == (
        True,
        1,
        0,
    )
    assert body["revisions"] == {str(path): body["revision"]}
    again = await tools.ok(ANNOTATE, schematic=str(path))
    assert (again["changed"], again["assigned"]) == (False, [])


async def test_scn_sch_031(tools: Tools, tmp_path: Path) -> None:
    path = resistors(tmp_path, ("R?", 30.48), ("R?", 10.16), ("R?", 20.32), ("R5", 40.64))
    await tools.ok(ANNOTATE, schematic=str(path))
    assert await references(tools, path) == ["R3", "R1", "R2", "R5"]


async def test_scn_sch_032(tools: Tools, tmp_path: Path) -> None:
    path = resistors(tmp_path, ("R5", 30.48), ("R5", 20.32))
    body = await tools.ok(ANNOTATE, schematic=str(path), dry_run=True)
    assert [d["reference"] for d in body["duplicates_before"]] == ["R5"]
    assert [(u["reference"], u["reason"]) for u in body["unresolved"]] == [
        ("R5", "duplicate_reference")
    ]
    outcome = body["outcome"]
    assert (outcome["status"], outcome["retry"]["safe"]) == ("partial", True)
    body = await tools.ok(ANNOTATE, schematic=str(path), resolve_duplicates=True)
    assert await references(tools, path) == ["R1", "R5"]
    assert (body["outcome"]["status"], body["unresolved"]) == ("complete", [])


async def test_scn_sch_033(tools: Tools, tmp_path: Path) -> None:
    path = resistors(tmp_path, ("RX1", 25.4), ("R1", 50.8))
    body = await tools.ok(ANNOTATE, schematic=str(path), reannotate={"RX1": "R"})
    assert (pairs(body), body["reannotate_count"]) == ([("RX1", "R2")], 1)
    error = await refused(tools, path, ANNOTATE, reannotate={"ZZ9": "R"})
    assert error["kind"] == "not_found"


def two_uses(
    folder: Path, major: int = 10, references: tuple[str, str, str] = ("R?", "R1", "C?")
) -> Design:
    design = Design(folder, major=major)
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (100, 100))
    design.root.box("B", child, (150, 100), page="3")
    child.symbol("R", references[0], (50.8, 50.8))
    child.symbol("R", references[0], (25.4, 76.2))
    design.root.symbol("R", references[1], (50.8, 50.8))
    design.root.symbol("ASYM", references[2], (76.2, 50.8))
    return design


async def test_scn_sch_034(tools: Tools, tmp_path: Path) -> None:
    design = two_uses(tmp_path)
    root = design.write()
    child = design.sheets["child.kicad_sch"].path
    saved = child.read_bytes()
    body = await tools.ok(ANNOTATE, schematic=str(child))
    assert sorted(a["to"] for a in body["assigned"]) == ["R2", "R3", "R4", "R5"]
    assert len({a["path"] for a in body["assigned"]}) == 2
    assert str(root) in body["sheets_consulted"]
    child.write_bytes(saved)
    body = await tools.ok(ANNOTATE, schematic=str(root), scope="hierarchy")
    assert set(body["revisions"]) == {str(root), str(child)}
    assert body["remaining_unannotated"] == 0
    assert not list((tmp_path / ".okm").rglob("journal/*.json"))
    error = await refused(
        tools, root, ANNOTATE, scope="hierarchy", expected_revision=body["revision"]
    )
    assert error["kind"] == "invalid_argument"


async def test_scn_sch_035(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    for x, unit, value in ((25.4, 1, None), (76.2, 2, None), (127, 1, "other")):
        design.root.symbol("OPAMP2", "U?", (x, 50.8), unit=unit, value=value)
    path = design.write()
    await tools.ok(ANNOTATE, schematic=str(path))
    assert await references(tools, path) == ["U1", "U1", "U2"]


async def test_scn_inv_sch_041(tools: Tools, tmp_path: Path) -> None:
    design = two_uses(tmp_path, references=("R?", "R?", "A?"))
    root = design.write()
    body = await tools.ok(
        ANNOTATE, schematic=str(root), scope="hierarchy", numbering="sheet_x100", order="y"
    )
    by_path: dict[str, list[str]] = {}
    for item in body["assigned"]:
        by_path.setdefault(item["path"], []).append(item["to"])
    assert [sorted(names) for names in by_path.values()] == [
        ["A101", "R101"],
        ["R201", "R202"],
        ["R301", "R302"],
    ]
    child = design.sheets["child.kicad_sch"].path
    # The part further up has the lower number.
    assert await references(tools, child) == ["R201", "R202"]


async def test_scn_inv_sch_042(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    for reference, x in (("R1", 25.4), ("R2", 50.8)):
        design.root.symbol("R", reference, (x, 50.8))
    design.root.power("GND", (76.2, 50.8))
    path = design.write()
    await tools.ok(ANNOTATE, schematic=str(path), action="clear")
    assert await references(tools, path) == ["R?", "R?", "#PWR001"]
    await tools.ok(ANNOTATE, schematic=str(path), start_number=10)
    assert await references(tools, path) == ["R10", "R11", "#PWR001"]
    await tools.ok(ANNOTATE, schematic=str(path), action="clear", include_power=True)
    assert await references(tools, path) == ["R?", "R?", "#PWR?"]


@pytest.mark.parametrize(
    ("stored", "argument", "reused"),
    [
        (None, None, False),
        (True, None, True),
        (True, False, False),
        (False, True, True),
    ],
)
async def test_reuse_follows_the_project(
    tools: Tools, tmp_path: Path, stored: bool | None, argument: bool | None, reused: bool
) -> None:
    path = resistors(tmp_path, ("R1", 25.4), ("R2", 50.8))
    project = path.with_suffix(".kicad_pro")
    content = json.loads(project.read_text() or "{}")
    if stored is not None:
        content.setdefault("schematic", {})["reuse_designators"] = stored
    project.write_text(json.dumps(content))
    options = {} if argument is None else {"allow_reuse": argument}
    await tools.ok(ANNOTATE, schematic=str(path), only_unannotated=False, **options)
    assert await references(tools, path) == (["R1", "R2"] if reused else ["R3", "R4"])


async def test_full_sheet_block(tools: Tools, tmp_path: Path) -> None:
    parts = [("R?", 2.54 * i) for i in range(101)]
    path = resistors(tmp_path, *parts)
    body = await tools.ok(ANNOTATE, schematic=str(path), numbering="sheet_x100")
    assert [u["reason"] for u in body["unresolved"]] == ["sheet_block_full"] * 2
    assert body["remaining_unannotated"] == 2


@pytest.mark.kicad
async def test_kicad_finds_every_part(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = two_uses(tmp_path, kicad_tools.major).write()
    await kicad_tools.ok(ANNOTATE, schematic=str(root), scope="hierarchy")
    found = await netlist(kicad_tools, root)
    names = sorted(c.reference for c in found.components)
    assert names == ["C1", "R1", "R2", "R3", "R4", "R5"]
    rules = await broken_rules(kicad_tools, root)
    assert not rules & {"unannotated", "duplicate_reference"}
