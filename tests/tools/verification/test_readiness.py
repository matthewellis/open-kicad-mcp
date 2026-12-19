# SPDX-License-Identifier: Apache-2.0
"""check_pcb_readiness, with the dry run of update_pcb_from_schematic as its sync check."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.sexpr import parse
from open_kicad_mcp.tools.verification.readiness import CHECKS, CheckResult, gate
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import add_resistor, edit, edit_project

from .fixtures import edit_board_file, zone


def by_id(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in result["checks"]}


def test_blocked_beats_fail_beats_pass() -> None:
    def results(**status: Any) -> list[CheckResult]:
        return [CheckResult(id=i, status=status.get(i, "pass"), summary="") for i in CHECKS]

    assert gate(results()) == "pass"
    assert gate(results(drc="fail")) == "fail"
    assert gate(results(drc="fail", erc="blocked")) == "blocked"
    assert gate(results(drc="not_requested")) == "blocked"
    assert gate(results()[:-1]) == "blocked"


@pytest.mark.kicad
async def test_scn_sc_ver_023(tools: KiCadTools, tmp_path: Path) -> None:
    """Everything passes, with evidence, so the verdict is READY."""
    project = write_divider_project(tmp_path / "p", major=tools.major)
    report = tmp_path / "ready.json"
    result = await tools.ok("check_pcb_readiness", project=str(project.project), output=str(report))
    checks = by_id(result)
    states = {name: c["status"] for name, c in checks.items()}
    assert set(states.values()) == {"pass"}, result
    assert result["verdict"] == "READY"
    assert result["blockers_total"] == 0
    assert result["gate_status"] == "pass"
    sync = checks["schematic_board_sync"]["evidence"]
    assert sync["tool"] == "update_pcb_from_schematic"
    assert sync["counts"]["changes"] == 0
    assert checks["drc"]["evidence"]["revision"] == result["revisions"]["board"]
    assert json.loads(report.read_bytes())["verdict"] == "READY"


def spoil(project: FixtureProject) -> None:
    edit(project.schematic, lambda r: void(add_resistor(r, project.name, "R9", 50.8, 50.8)))

    def change(doc: BoardDoc) -> None:
        part = next(f for f in doc.footprints() if reference_of(f) == "R2")
        doc.root.remove(part)
        corners = [(106.0, 106.5), (126.0, 106.5), (126.0, 109.0), (106.0, 109.0)]
        zone(doc, "/GND", corners, "pour")
        for node in list(doc.root.find_all("gr_rect")):
            doc.root.remove(node)

    edit_board_file(project.board, change)
    edit_project(project, lambda d: d.update(erc={"erc_exclusions": ["garbled"]}))


def void(_: object) -> None:
    return None


@pytest.mark.kicad
async def test_scn_sc_ver_024(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    spoil(project)
    result = await tools.ok("check_pcb_readiness", project=str(project.project))
    checks = by_id(result)
    for name in ("erc", "erc_exclusions", "schematic_parity", "board_outline", "zones_filled"):
        assert checks[name]["status"] == "fail", checks[name]
    assert checks["erc"]["blockers"][0]["code"] == "pin_not_connected"
    assert checks["erc_exclusions"]["blockers"][0]["code"] == "unrecognized"
    assert any("R2" in b["message"] for b in checks["schematic_parity"]["blockers"])


@pytest.mark.kicad
async def test_scn_sc_ver_025(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    spoil(project)
    result = await tools.ok("check_pcb_readiness", project=str(project.project), checks=["erc"])
    checks = by_id(result)
    assert result["verdict"] == "INCOMPLETE"
    assert checks["erc"]["status"] == "fail"
    assert checks["drc"]["status"] == "not_requested"

    result = await tools.ok("check_pcb_readiness", project=str(project.project))
    checks = by_id(result)
    if tools.major < 10:
        # kicad-cli 9 cannot refill the zone, so DRC is incomplete, which outranks a failure.
        assert result["verdict"] == "INCOMPLETE"
        assert "zones_unfilled" in {b["code"] for b in checks["drc"]["blockers"]}
    else:
        assert result["verdict"] == "NOT READY"
    assert checks["erc"]["blockers"]
    sync = checks["schematic_board_sync"]
    assert sync["status"] == "fail", sync
    codes = {b["code"] for b in sync["blockers"]}
    assert {"footprints_added"} <= codes, sync
    assert sync["evidence"]["counts"]["footprints_added"] >= 1


def files_of(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.kicad
async def test_pending_changes_fail_the_sync_and_change_nothing(
    tools: KiCadTools, tmp_path: Path
) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def drop(doc: BoardDoc) -> None:
        doc.root.remove(next(f for f in doc.footprints() if reference_of(f) == "R2"))

    edit_board_file(project.board, drop)
    before = files_of(project.folder)
    result = await tools.ok(
        "check_pcb_readiness", project=str(project.project), checks=["schematic_board_sync"]
    )
    sync = by_id(result)["schematic_board_sync"]
    assert sync["status"] == "fail"
    assert result["verdict"] == "INCOMPLETE"
    assert [b["code"] for b in sync["blockers"]] == ["footprints_added"]
    assert sync["evidence"]["counts"]["footprints_added"] == 1
    assert files_of(project.folder) == before


@pytest.mark.kicad
async def test_a_sync_conflict_blocks(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def twin(doc: BoardDoc) -> None:
        part = next(f for f in doc.footprints() if reference_of(f) == "R1")
        copy = part.copy()
        doc.root.insert_after(part, copy)

    edit_board_file(project.board, twin)
    result = await tools.ok(
        "check_pcb_readiness", project=str(project.project), checks=["schematic_board_sync"]
    )
    sync = by_id(result)["schematic_board_sync"]
    assert sync["status"] == "blocked", sync
    assert sync["blockers"]
    assert sync["evidence"]["counts"]["conflicts"] >= 1


async def test_without_kicad_nothing_passes_by_default(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "none"))
    project = write_divider_project(tmp_path / "p")
    result = await tools.ok("check_pcb_readiness", project=str(project.project))
    checks = by_id(result)
    for name in ("erc", "erc_exclusions", "schematic_board_sync", "drc", "unconnected"):
        assert checks[name]["status"] == "blocked"
    assert checks["schematic_parity"]["status"] == "blocked"
    assert checks["board_outline"]["status"] == checks["zones_filled"]["status"] == "pass"
    for bad in ({"checks": ["nope"]}, {"output": str(tmp_path / "x.txt")}):
        error = await tools.fail("check_pcb_readiness", project=str(project.project), **bad)
        assert error["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_switched_off_checks_block(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def switch_off(data: dict[str, Any]) -> None:
        data["board"]["design_settings"]["rule_severities"] = {"clearance": "ignore"}
        data["erc"] = {"rule_severities": {"pin_not_connected": "ignore"}}

    edit_project(project, switch_off)
    checks = by_id(await tools.ok("check_pcb_readiness", project=str(project.project)))
    assert checks["drc"]["status"] == checks["erc"]["status"] == "blocked"


_STROKE = '(stroke (width 0.05) (type default)) (layer "Edge.Cuts")'
_CIRCLE = f"(gr_circle (center 116 102) (end 126 102) {_STROKE} (fill no))"
_RECT = f"(gr_rect (start 100 90) (end 132 115) {_STROKE} (fill no))"
_POLY = f"(gr_poly (pts (xy 100 90) (xy 132 90) (xy 132 115) (xy 100 115)) {_STROKE} (fill no))"
#: A slot with round ends: two lines and two arcs.
_SLOT = " ".join(
    [
        f"(gr_line (start 105 95) (end 125 95) {_STROKE})",
        f"(gr_arc (start 125 95) (mid 130 100) (end 125 105) {_STROKE})",
        f"(gr_line (start 125 105) (end 105 105) {_STROKE})",
        f"(gr_arc (start 105 105) (mid 100 100) (end 105 95) {_STROKE})",
    ]
)
#: A bulging top edge drawn as a Bézier curve, closed by three lines.
_CURVE = " ".join(
    [
        f"(gr_curve (pts (xy 100 100) (xy 105 85) (xy 125 85) (xy 130 100)) {_STROKE})",
        f"(gr_line (start 130 100) (end 130 115) {_STROKE})",
        f"(gr_line (start 130 115) (end 100 115) {_STROKE})",
        f"(gr_line (start 100 115) (end 100 100) {_STROKE})",
    ]
)
_HOLE = f"(gr_circle (center 103 93) (end 104 93) {_STROKE} (fill no))"
_FAR = f"(gr_circle (center 200 200) (end 205 200) {_STROKE} (fill no))"
_DOT = f"(gr_circle (center 140 140) (end 140 140) {_STROKE} (fill no))"
_OPEN = f"(gr_line (start 140 90) (end 150 90) {_STROKE})"


def with_outline(path: Path, shapes: str) -> None:
    """Swap the board's Edge.Cuts rectangle for ``shapes``."""

    def change(doc: BoardDoc) -> None:
        root = doc.document.root
        old = next(n for n in root.nodes() if n.value_of("layer") == "Edge.Cuts")
        tail = root.find("embedded_fonts") or old
        for node in parse(f"(x {shapes})").root.nodes():
            root.insert_before(tail, node.copy())
        root.remove(old)

    edit_board_file(path, change)


@pytest.mark.parametrize(
    ("shapes", "status", "outer", "cutouts", "codes"),
    [
        (_CIRCLE, "pass", 1, 0, []),
        (_RECT, "pass", 1, 0, []),
        (_POLY, "pass", 1, 0, []),
        (_SLOT, "pass", 1, 0, []),
        (_CURVE, "pass", 1, 0, []),
        (f"{_RECT} {_HOLE}", "pass", 1, 1, []),
        (f"{_CIRCLE} {_FAR}", "fail", 2, 0, ["outlines"]),
        (f"{_POLY} {_OPEN}", "fail", 1, 0, ["outline_open"]),
        (f"{_RECT} {_DOT}", "pass", 1, 0, []),
    ],
    ids=["circle", "rect", "poly", "arcs", "curve", "cutout", "two", "open", "dot"],
)
async def test_every_edge_cuts_shape_counts_in_the_outline(
    tmp_path: Path, shapes: str, status: str, outer: int, cutouts: int, codes: list[str]
) -> None:
    """Regression: a circle on Edge.Cuts crashed the outline check with internal_error."""
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "none"))
    project = write_divider_project(tmp_path / "p")
    with_outline(project.board, shapes)
    result = await tools.ok(
        "check_pcb_readiness", project=str(project.project), checks=["board_outline"]
    )
    outline = by_id(result)["board_outline"]
    assert outline["status"] == status, outline
    assert outline["evidence"]["counts"] == {"outer_loops": outer, "cutouts": cutouts}
    assert outline["evidence"]["tool"] == "board_file"
    assert [b["code"] for b in outline["blockers"]] == codes
