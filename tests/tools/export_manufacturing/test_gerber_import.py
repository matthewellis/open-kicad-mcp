# SPDX-License-Identifier: Apache-2.0
"""import_gerbers_to_board on hand-written files, without KiCad (A-GBR-07)."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.helpers import Tools

from .gerber_files import HAND, board_set

TOP, BOTTOM, SILK, EDGE = (
    "demo-F_Cu.gtl",
    "demo-B_Cu.gbl",
    "demo-F_Silkscreen.gto",
    "demo-Edge_Cuts.gm1",
)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


def items(path: Path, head: str) -> list[Node]:
    return list(parse_file(path).root.find_all(head))


def at(node: Node, head: str = "at") -> tuple[float, float]:
    point = node.find(head)
    assert point is not None
    return point.get_float(0) or 0.0, point.get_float(1) or 0.0


async def test_defaults_on_the_hand_board(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    target = tmp_path / "out.kicad_pcb"
    result = await tools.ok("import_gerbers_to_board", directory=str(folder), output=str(target))
    assert result["output"] == str(target.resolve())
    assert result["changed"] is True
    assert [w["code"] for w in result["warnings"]] == ["not_validated"]
    assert result["layer_map_used"] == {
        TOP: "F.Cu", BOTTOM: "B.Cu", SILK: "F.SilkS", EDGE: "Edge.Cuts"
    }  # fmt: skip
    created = result["created"]
    assert (created["vias"], created["tracks"], created["holes"]) == (1, 1, 0)

    vias = items(target, "via")
    assert at(vias[0]) == (15, -5)
    assert vias[0].value_of("size") == "0.6"
    assert vias[0].value_of("drill") == "0.3"
    assert vias[0].value_of("net") == "/GND"
    track = items(target, "segment")[0]
    assert (at(track, "start"), at(track, "end")) == ((6, -5), (15, -5))
    assert track.value_of("width") == "0.25"
    assert track.value_of("net") == "/GND"

    edges = [n for n in items(target, "gr_line") if n.value_of("layer") == "Edge.Cuts"]
    assert len(edges) == 4
    xs = {at(e, "start")[0] for e in edges} | {at(e, "end")[0] for e in edges}
    ys = {at(e, "start")[1] for e in edges} | {at(e, "end")[1] for e in edges}
    assert (xs, ys) == ({0, 20}, {0, -10})
    # The two SMD pads became filled polygons, the silkscreen a line.
    polys = items(target, "gr_poly")
    assert sorted(p.value_of("layer") or "" for p in polys) == ["F.Cu", "F.Cu"]
    assert [n.value_of("layer") for n in items(target, "gr_line")].count("F.SilkS") == 1
    root = parse_file(target).root
    assert root.value_of("version") == "20260206" or int(root.value_of("version") or 0) > 20250000


async def test_pads_zones_and_holes(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    (folder / "demo-NPTH.drl").write_text(
        "M48\n; #@! TF.FileFunction,NonPlated,1,2,NPTH\nFMAT,2\nMETRIC\nT1C3.2\n%\nG90\nG05\n"
        "T1\nX2.000Y8.000\nM30\n"
    )
    target = tmp_path / "pads.kicad_pcb"
    result = await tools.ok(
        "import_gerbers_to_board", directory=str(folder), output=str(target),
        flashes_as="pads", draws_as="graphics",
    )  # fmt: skip
    created = result["created"]
    # Two SMD pads, the via's pads and hole as one plated pad, and the NPTH hole.
    assert (created["vias"], created["tracks"]) == (0, 0)
    assert created["holes"] == 1
    assert created["footprints"] == 4
    footprints = items(target, "footprint")
    pads = [p for f in footprints for p in f.find_all("pad")]
    kinds = sorted((p.get(1) or "", p.get(2) or "") for p in pads)
    assert kinds.count(("smd", "rect")) == 2
    assert kinds.count(("np_thru_hole", "circle")) == 1
    assert kinds.count(("thru_hole", "circle")) == 1
    vin = [p for p in pads if p.value_of("net") == "/VIN"]
    assert len(vin) == 1
    assert {f.get(0) for f in footprints} >= {"gerber_import:D10", "gerber_import:Hole_3.2mm"}

    skipped = await tools.ok(
        "import_gerbers_to_board", directory=str(folder), output=str(tmp_path / "s.kicad_pcb"),
        drill_unmatched="skip", flashes_as="graphics",
    )  # fmt: skip
    # With flashes as graphics no flash takes a hole, so both holes are listed.
    assert len([s for s in skipped["skipped"] if s["reason"].startswith("hole at")]) == 2


async def test_regions_as_zones(tools: Tools, tmp_path: Path) -> None:
    folder = tmp_path / "set"
    folder.mkdir()
    region = (
        "%TF.FileFunction,Copper,L1,Top*%\n%FSLAX46Y46*%\n%MOMM*%\n%TO.N,GND*%\n"
        "G36*\nX0Y0D02*\nX10000000Y0D01*\nX10000000Y10000000D01*\nX0Y10000000D01*\nX0Y0D01*\nG37*\n"
        "%LPC*%\nG36*\nX4000000Y4000000D02*\nX6000000Y4000000D01*\nX6000000Y6000000D01*\n"
        "X4000000Y6000000D01*\nX4000000Y4000000D01*\nG37*\nM02*\n"
    )
    (folder / "pour-F_Cu.gtl").write_text(region)
    target = tmp_path / "zones.kicad_pcb"
    result = await tools.ok(
        "import_gerbers_to_board", directory=str(folder), output=str(target), regions_as="zones"
    )
    assert result["created"]["zones"] == 1
    assert "no_profile_layer" in [w["code"] for w in result["warnings"]]
    zone = items(target, "zone")[0]
    assert zone.value_of("net") == "GND"
    # The cleared square is a hole in the zone's outline and in its fill.
    assert len(list(zone.find_all("polygon"))) == 2
    assert len(list(zone.find_all("filled_polygon"))) == 2


async def test_target_version_9_declares_nets(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    target = tmp_path / "nine.kicad_pcb"
    await tools.ok(
        "import_gerbers_to_board", directory=str(folder), output=str(target), target_version="9"
    )
    root = parse_file(target).root
    assert int(root.value_of("version") or 0) < 20250000
    nets = {n.get(1): n.get(0) for n in root.find_all("net")}
    assert nets == {"": "0", "/GND": "1", "/VIN": "2"}
    assert items(target, "via")[0].value_of("net") == "1"


async def test_scn_sc_inv_gbr_012_refusals(tools: Tools, tmp_path: Path) -> None:
    folder = board_set(tmp_path / "set")
    existing = tmp_path / "there.kicad_pcb"
    existing.write_text("keep")
    failed = await tools.fail(
        "import_gerbers_to_board", directory=str(folder), output=str(existing)
    )
    assert (failed["kind"], failed["reason"]) == ("conflict", "target_exists")
    assert existing.read_text() == "keep"

    common = {"directory": str(folder), "output": str(tmp_path / "new.kicad_pcb")}
    for layer_map, reason in (
        ({TOP: "F.Cu", BOTTOM: "F.Cu"}, "copper_layer_twice"),
        ({TOP: "Top.Copper"}, "unknown_layer"),
        ({"missing.gbr": "F.Cu"}, "file_not_in_set"),
    ):
        failed = await tools.fail("import_gerbers_to_board", **common, layer_map=layer_map)
        assert (failed["kind"], failed["reason"]) == ("invalid_argument", reason)
    failed = await tools.fail(
        "import_gerbers_to_board", **common, layer_map={TOP: "In3.Cu"}, copper_layers=2
    )
    assert (failed["reason"], failed["needed"]) == ("too_few_copper_layers", 6)
    assert not (tmp_path / "new.kicad_pcb").exists()

    # An explicit map: silkscreen left out by mapping it to a user layer, In1 made of B.Cu.
    mapped = await tools.ok(
        "import_gerbers_to_board", **common, layer_map={BOTTOM: "In1.Cu", SILK: "Dwgs.User"}
    )
    assert mapped["layer_map_used"][BOTTOM] == "In1.Cu"
    assert mapped["layer_map_used"][SILK] == "Dwgs.User"
    # F.Cu is the only outer copper layer now, so its flash alone makes the via.
    assert mapped["created"]["vias"] == 1


async def test_macro_flashes_are_approximations(tools: Tools, tmp_path: Path) -> None:
    folder = tmp_path / "set"
    folder.mkdir()
    text = HAND["macro thermal, turned"].text
    (folder / "x-F_Cu.gtl").write_text(
        text.replace("%FSLAX", "%TF.FileFunction,Copper,L1,Top*%\n%FSLAX", 1)
    )
    result = await tools.ok(
        "import_gerbers_to_board", directory=str(folder), output=str(tmp_path / "m.kicad_pcb"),
        flashes_as="pads",
    )  # fmt: skip
    kinds = {a["kind"] for a in result["approximations"]}
    assert "flash_polygon" in kinds
    assert result["created"]["graphics"] >= 1
