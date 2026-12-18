# SPDX-License-Identifier: Apache-2.0
"""Footprint search, listing and description."""

from __future__ import annotations

from typing import Any

import pytest

from tests.helpers import Tools

from .conftest import World


def ids(result: dict[str, Any]) -> list[str]:
    return [r["lib_id"] for r in result["results"]]


async def test_scn_sc_lib_006(tools: Tools, world: World) -> None:
    for name in ("R_0805_2012Metric", "C_0603", "R_0603_1608Metric"):
        world.footprint(world.footprints / f"F.pretty/{name}.kicad_mod", '(descr "Chip (SMD)")')
    world.table(world.config / "fp-lib-table", [("F", "${KICAD10_FOOTPRINT_DIR}/F.pretty")])
    result = await tools.ok("search_footprints", query="r_*metric")
    assert ids(result) == ["F:R_0603_1608Metric", "F:R_0805_2012Metric"]
    assert {r["match"] for r in result["results"]} == {"prefix"}
    for query in ("0.5", "("):
        assert (await tools.ok("search_footprints", query=query))["count"] == 0
    result = await tools.ok("search_footprints", query="R_0603_1608Metric")
    assert result["results"][0]["match"] == "exact"
    assert (await tools.ok("search_footprints", query="*"))["count"] == 3
    result = await tools.ok("search_footprints", query="(smd", match_metadata=True)
    assert [(r["match"], r["description"]) for r in result["results"]] == [
        ("metadata", "Chip (SMD)")
    ] * 3


async def test_scn_sc_lib_007(tools: Tools, world: World) -> None:
    rows: list[tuple[str, str]] = []
    for i in range(200):
        world.footprint(world.footprints / f"S{i:03}.pretty/X_TEST_{i}.kicad_mod")
        rows.append((f"S{i:03}", f"${{KICAD10_FOOTPRINT_DIR}}/S{i:03}.pretty"))
    world.table(world.config / "fp-lib-table", rows)
    world.footprint(world.project / "user.pretty/X_TEST.kicad_mod")
    world.table(world.project / "fp-lib-table", [("user", "${KIPRJMOD}/user.pretty")])
    project = str(world.project)
    only = await tools.ok(
        "search_footprints", query="X_TEST", library="USER", limit=1, project=project
    )
    assert ids(only) == ["user:X_TEST"]
    assert not only["truncated"]
    everywhere = await tools.ok("search_footprints", query="X_TEST", project=project, limit=5)
    assert ids(everywhere)[:2] == ["user:X_TEST", "S000:X_TEST_0"]
    assert (everywhere["count"], everywhere["total_matches"]) == (5, 201)
    assert everywhere["truncated"]
    without = await tools.ok("search_footprints", query="X_TEST", limit=1000)
    assert "user:X_TEST" not in ids(without)
    assert (await tools.fail("search_footprints", query="x", library="user"))["kind"] == "not_found"
    for bad in ({"limit": 0}, {"limit": 1001}, {"library": " "}):
        error = await tools.fail("search_footprints", query="x", **bad)
        assert (error["kind"], error["field"]) == ("invalid_argument", next(iter(bad)))


async def test_scn_sc_lib_008(tools: Tools, world: World) -> None:
    folder = world.footprints / "L.pretty"
    for name in ("b", "a", "B2"):
        world.footprint(folder / f"{name}.kicad_mod")
    (folder / "readme.txt").write_text("x")
    for i in range(150):
        world.footprint(world.footprints / f"Big.pretty/R_{i:04}.kicad_mod")
    # Found through the stock folder: neither is in a table.
    for library, nickname in ((str(folder), "L"), ("L", "L")):
        result = await tools.ok("list_library_footprints", library=library)
        assert result["footprints"] == ["a", "b", "B2"]
        assert result["library"] == nickname
    result = await tools.ok("list_library_footprints", library="Big")
    assert (len(result["footprints"]), result["total"], result["truncated"]) == (100, 150, True)
    result = await tools.ok("list_library_footprints", library="Big", filter="014")
    assert (result["total"], result["truncated"]) == (11, False)
    error = await tools.fail("list_library_footprints", library="Big", limit=0)
    assert error["kind"] == "invalid_argument"
    error = await tools.fail("list_library_footprints", library=str(folder / "a.kicad_mod"))
    assert error["kind"] == "invalid_argument"
    error = await tools.fail("list_library_footprints", library="Nope")
    assert error["kind"] == "not_found"


FULL = """
(descr "Chip") (tags "chip smd") (attr smd exclude_from_bom) (net_tie_pad_groups "1,2")
(fp_line (start -1 -1) (end 1 -1) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))
(fp_circle (center 0 0) (end 0.5 0) (stroke (width 0.1) (type solid)) (fill yes)
  (layer "F.SilkS") (uuid "u-1"))
(fp_curve (pts (xy 0 0) (xy 0 1) (xy 1 1) (xy 1 0)) (stroke (width 0.1) (type solid))
  (layer "F.Fab"))
(fp_rect (start -1.5 -0.8) (end 1.5 0.8) (stroke (width 0.05) (type solid)) (fill no)
  (layer "F.CrtYd"))
(fp_arc (start 1 0) (mid 0 1) (end -1 0) (stroke (width 0.05) (type solid)) (layer "B.CrtYd"))
(pad "1" smd roundrect (at -0.5 0) (size 0.5 0.6) (layers "F.Cu" "F.Mask")
  (roundrect_rratio 0.25) (zone_connect 2))
(pad "2" thru_hole oval (at 0.5 0 90) (size 1 2) (drill oval 0.6 1.2 (offset 0.1 0))
  (layers "*.Cu") (uuid "p-2"))
(pad "" np_thru_hole circle (at 3 0) (size 1 1) (drill 1) (layers "*.Cu"))
(model "${KICAD10_3DMODEL_DIR}/x.step" (hide yes) (offset (xyz 0 0 1)) (scale (xyz 1 1 1))
  (rotate (xyz 0 0 90)))
"""


async def test_scn_sc_lib_009(tools: Tools, world: World) -> None:
    file = world.footprint(world.footprints / "Lib.pretty/FP.kicad_mod", FULL)
    info = await tools.ok("get_footprint_info", footprint="Lib:FP")
    assert info["pad_numbers"] == ["1", "2"]
    assert info["pad_count"] == 3
    front, back = info["courtyard"]["front"], info["courtyard"]["back"]
    assert (front["width"], front["height"]) == (3.0, 1.6)
    # The arc is the half circle through (0, 1).
    assert (back["x_min"], back["y_min"], back["x_max"], back["y_max"]) == (-1, 0, 1, 1)
    assert info["attributes"]["type"] == "smd"
    assert info["attributes"]["exclude_from_bom"]
    assert info["has_3d_model"]
    assert info["models"][0]["hidden"]
    assert info["models"][0]["rotate"]["z"] == 90
    assert info["tags"] == ["chip", "smd"]
    assert info["net_tie_pad_groups"] == ["1,2"]
    assert info["layers"] == ["*.Cu", "B.CrtYd", "F.CrtYd", "F.Cu", "F.Fab", "F.Mask", "F.SilkS"]
    assert info["pads"] is None
    assert info["graphics"] is None

    info = await tools.ok(
        "get_footprint_info", footprint=str(file), include_pads=True, graphics_layer="F.SilkS"
    )
    assert info["lib_id"] == "Lib:FP"
    assert info["coordinate_space"] == "footprint_local"
    one, two, hole = info["pads"]
    assert (one["zone_connect"], one["roundrect_rratio"], one["drill"]) == ("solid", 0.25, None)
    assert two["rotation"] == 90
    assert two["uuid"] == "p-2"
    assert two["drill"] == {"shape": "oval", "w": 0.6, "h": 1.2, "offset": {"x": 0.1, "y": 0}}
    assert hole["drill"]["shape"] == "circle"
    assert hole["zone_connect"] == "inherited"
    assert info["graphic_count"] == 2
    line, circle = info["graphics"]
    assert line["type"] == "line"
    assert line["item_id"].startswith("index:")
    assert (circle["radius"], circle["fill"], circle["item_id"]) == (0.5, "solid", "u-1")
    info = await tools.ok(
        "get_footprint_info", footprint="FP", library="Lib", include_graphics=True
    )
    assert [g["type"] for g in info["graphics"]] == ["line", "circle", "curve", "rect", "arc"]
    assert len(info["graphics"][2]["points"]) == 4


async def test_get_footprint_info_errors(tools: Tools, world: World) -> None:
    world.footprint(world.footprints / "Lib.pretty/R_0603.kicad_mod", FULL)
    world.table(world.config / "fp-lib-table", [("Known", "/nope/Known.pretty")])
    error = await tools.fail("get_footprint_info", footprint="Other:R", library="Lib")
    assert (error["kind"], error["field"]) == ("invalid_argument", "library")
    error = await tools.fail("get_footprint_info", footprint="Gone:R")
    assert error["kind"] == "not_found"
    assert error["known_libraries"] == ["Known"]
    assert str(world.footprints) in error["searched"]
    error = await tools.fail("get_footprint_info", footprint="Lib:R_0604")
    assert (error["kind"], error["suggestions"]) == ("not_found", ["R_0603"])
    error = await tools.fail("get_footprint_info", footprint="Known:R")
    assert error["kind"] == "not_found"
    for bad in ({"footprint": "R_0603"}, {"footprint": "Lib:R_0603", "graphics_layer": "F.Silk"}):
        assert (await tools.fail("get_footprint_info", **bad))["kind"] == "invalid_argument"
    wrong = world.project / "wrong.kicad_mod"
    for text in ("(kicad_pcb)", '(footprint "x" (pad "1" smd rect (size 1 1)))', "(footprint"):
        wrong.write_text(text)
        error = await tools.fail("get_footprint_info", footprint=str(wrong))
        assert error["kind"] == "invalid_argument"
    error = await tools.fail("get_footprint_info", footprint=str(world.project / "no.kicad_mod"))
    assert error["kind"] == "not_found"
    assert (await tools.fail("get_footprint_info", footprint="/etc/x.kicad_mod"))[
        "kind"
    ] == "path_not_allowed"


@pytest.mark.parametrize("name", ["../x", "a/b"])
async def test_item_names_cannot_leave_the_library(tools: Tools, world: World, name: str) -> None:
    (world.footprints / "Lib.pretty").mkdir()
    error = await tools.fail("get_footprint_info", footprint=name, library="Lib")
    assert error["kind"] == "invalid_argument"
