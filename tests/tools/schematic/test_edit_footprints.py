# SPDX-License-Identifier: Apache-2.0
"""assign_footprints."""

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


def footprint(name: str, pads: list[str], *, hole: bool = False) -> str:
    items = "".join(
        f'(pad "{p}" smd rect (at {i} 0) (size 1 1) (layers "F.Cu"))' for i, p in enumerate(pads)
    )
    extra = '(pad "" np_thru_hole circle (at 9 9) (size 1 1) (drill 1) (layers "*.Cu"))'
    return (
        f'(footprint "{name}" (version 20240108) (generator "t") (layer "F.Cu") {items}'
        + (extra if hole else "")
        + ")"
    )


def project(folder: Path, major: int = 10) -> Path:
    """R1 and R2 of 10k, U1 an IC; a project footprint library fp."""
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    design.root.symbol("R", "R2", (76.2, 50.8), value="10k")
    design.root.symbol("IC", "U1", (127, 50.8))
    root = design.write()
    text = root.read_text().replace(
        '(symbol "lib:R"', '(symbol "lib:R" (property "ki_fp_filters" "R_* fp:*0805*")', 1
    )
    root.write_text(text)
    library = folder / "fp.pretty"
    library.mkdir()
    for name, pads in (
        ("R_0603", ["1", "2"]),
        ("R_0805", ["1", "2"]),
        ("C_0603", ["1", "2"]),
        ("SOIC-7", [str(n) for n in range(1, 8)]),
    ):
        (library / f"{name}.kicad_mod").write_text(footprint(name, pads, hole=name == "SOIC-7"))
    (folder / "fp-lib-table").write_text(
        '(fp_lib_table (version 7) (lib (name "fp")(type "KiCad")(uri "${KIPRJMOD}/fp.pretty")'
        '(options "")(descr "")))'
    )
    return root


def footprints(root: Path) -> dict[str, str]:
    sheet = parse(root.read_bytes()).root
    return {
        node_property(s, "Reference"): node_property(s, "Footprint")
        for s in sheet.find_all("symbol")
    }


async def test_scn_sc_inv_sch_017_suggest_and_apply(tools: Tools, tmp_path: Path) -> None:
    root = project(tmp_path / "p")
    equ = tmp_path / "p" / "parts.equ"
    equ.write_text("# values\n'10k' 'fp:R_0603'\n")
    # Only the project's library, so that the footprints of an installed KiCad stay out.
    body = await tools.ok(
        "assign_footprints",
        action="suggest",
        schematic=str(root),
        equ_files=[str(equ)],
        library="fp",
        sources=["equ_files", "footprint_filters", "pin_count"],
    )
    by_reference = {s["reference"]: s for s in body["suggestions"]}
    assert sorted(by_reference) == ["R1", "R2", "U1"]
    first = by_reference["R1"]["candidates"]
    assert first[0] == {
        "footprint": "fp:R_0603",
        "score": 170,
        "reasons": ["equ_match", "filter_match", "pad_count_match"],
    }
    assert [c["footprint"] for c in first] == ["fp:R_0603", "fp:R_0805"]
    assert by_reference["R1"]["pin_count"] == 2
    # U1 has no filters, so its candidates are those with as many pads.
    assert [c["footprint"] for c in by_reference["U1"]["candidates"]] == ["fp:SOIC-7"]
    body = await tools.ok(
        "assign_footprints", action="suggest", schematic=str(root), references=["U1"]
    )
    assert body["suggestions"][0]["candidates"] == []
    assert "pin_count_needs_library" in [w["code"] for w in body["warnings"]]

    body = await tools.ok(
        "assign_footprints",
        action="apply",
        schematic=str(root),
        assignments=[
            {"reference": "R1", "footprint": "fp:R_0603"},
            {"reference": "R2", "footprint": "fp:R_9999"},
        ],
    )
    assert body["assigned"] == [
        {"reference": "R1", "from": "", "to": "fp:R_0603", "schematic": str(root)}
    ]
    assert body["skipped"] == [
        {"reference": "R2", "reason": "unknown_footprint", "footprint": "fp:R_9999"}
    ]
    assert footprints(root) == {"R1": "fp:R_0603", "R2": "", "U1": ""}


CMP = """Cmp-Mod V01 Created by test

BeginCmp
TimeStamp = /00000000-0000-0000-0000-000000000000;
Reference = R1;
ValeurCmp = 10k;
IdModule  = fp:R_0805;
EndCmp

BeginCmp
TimeStamp = /x;
Reference = R2;
ValeurCmp = 10k;
IdModule  = fp:R_0805;
EndCmp

EndListe
"""


async def test_scn_sc_inv_sch_018_import_cmp(tools: Tools, tmp_path: Path) -> None:
    root = project(tmp_path / "p")
    await tools.ok(
        "assign_footprints",
        action="apply",
        schematic=str(root),
        assignments=[{"reference": "R1", "footprint": "fp:R_0603"}],
    )
    cmp = tmp_path / "p" / "p.cmp"
    cmp.write_text(CMP)
    args = {"action": "import_cmp", "schematic": str(root), "cmp_file": str(cmp)}
    plan = await tools.ok("assign_footprints", **args, dry_run=True)
    assert [a["reference"] for a in plan["assigned"]] == ["R2"]
    assert plan["skipped"] == [{"reference": "R1", "reason": "non_empty", "footprint": "fp:R_0805"}]
    assert footprints(root)["R2"] == ""
    assert plan["changed"] is False
    body = await tools.ok("assign_footprints", **args, expected_plan_revision=plan["plan_revision"])
    assert body["changed"] is True
    assert footprints(root)["R2"] == "fp:R_0805"
    error = await tools.fail("assign_footprints", **args, expected_plan_revision="p1:old")
    assert error["kind"] == "stale_target"
    cmp.write_text("not a cmp file")
    error = await tools.fail("assign_footprints", **args)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "cmp_parse_failed")


async def test_cmp_matches_by_path(tools: Tools, tmp_path: Path) -> None:
    root = project(tmp_path / "p")
    sheet = parse(root.read_bytes()).root
    uuid = next(
        s.value_of("uuid")
        for s in sheet.find_all("symbol")
        if node_property(s, "Reference") == "R2"
    )
    cmp = tmp_path / "p" / "p.cmp"
    cmp.write_text(CMP.replace("/x;", f"/{uuid};").replace("Reference = R2", "Reference = R7"))
    body = await tools.ok(
        "assign_footprints", action="import_cmp", schematic=str(root), cmp_file=str(cmp)
    )
    assert sorted(a["reference"] for a in body["assigned"]) == ["R1", "R2"]


async def test_errors(tools: Tools, tmp_path: Path) -> None:
    root = project(tmp_path / "p")
    bad = tmp_path / "p" / "bad.equ"
    bad.write_text("10k fp:R_0603\n")
    error = await tools.fail(
        "assign_footprints", action="suggest", schematic=str(root), equ_files=[str(bad)]
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "equ_parse_failed")
    error = await tools.fail("assign_footprints", action="apply", schematic=str(root))
    assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "assign_footprints",
        action="import_cmp",
        schematic=str(root),
        cmp_file=str(tmp_path / "none.cmp"),
    )
    assert error["kind"] == "not_found"


@pytest.mark.kicad
async def test_kicad_reads_the_footprints(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = project(tmp_path / "p", kicad_tools.major)
    await kicad_tools.ok(
        "assign_footprints",
        action="apply",
        schematic=str(root),
        assignments=[
            {"reference": "R1", "footprint": "fp:R_0603"},
            {"reference": "U1", "footprint": "fp:SOIC-7"},
        ],
    )
    runner = CliRunner(str(kicad_tools.server.settings.kicad_cli), timeout_s=90)
    netlist = await export_netlist(runner, root)
    found = {c.reference: c.footprint for c in netlist.components}
    assert found == {"R1": "fp:R_0603", "R2": "", "U1": "fp:SOIC-7"}
