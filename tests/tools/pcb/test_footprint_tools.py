# SPDX-License-Identifier: Apache-2.0
"""The footprint tools on closed boards. R1 (10k), R2 (4k7) and J1 come from the fixture."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access, item_id
from open_kicad_mcp.kicad.board.footprint_model import reference_of, xyz_of
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sexpr import Node, build, parse, parse_file
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

RESISTOR = "okm_fixture:R_0805"


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


def divider(folder: Path, major: int) -> str:
    return str(write_divider_project(folder / "project", major=major).board)


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return divider(tmp_path, request.param)


@pytest.fixture
def board10(tmp_path: Path) -> str:
    return divider(tmp_path, 10)


def change(board: str, edit: Any) -> None:
    document = parse_file(Path(board))
    edit(document.root)
    Path(board).write_bytes(document.to_bytes())


def footprint(root: Node, reference: str) -> Node:
    return next(
        f
        for f in root.find_all("footprint")
        if any(p.get(0) == "Reference" and p.get(1) == reference for p in f.find_all("property"))
    )


def stored(board: str, reference: str) -> Node:
    return footprint(parse_file(Path(board)).root, reference)


async def refused(tools: Tools, board: str, tool: str, **arguments: Any) -> dict[str, Any]:
    before = Path(board).read_bytes()
    error = await tools.fail(tool, board=board, **arguments)
    assert Path(board).read_bytes() == before
    return error


async def where(tools: Tools, board: str, reference: str) -> tuple[float, float]:
    found = await tools.ok("find_footprint", board=board, reference=reference)
    return found["matches"][0]["x"], found["matches"][0]["y"]


# --- Placing ------------------------------------------------------------------------------------


async def test_scn_pcb_028_place_file(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "place_footprint",
        board=board,
        footprint=RESISTOR,
        reference="R9",
        x=10,
        y=10,
        rotation=90,
        value="1k",
    )
    assert (body["source"], body["changed"], body["saved"]) == ("file", True, None)
    assert {k: body[k] for k in ("reference", "footprint", "value", "x", "y", "rotation")} == {
        "reference": "R9",
        "footprint": RESISTOR,
        "value": "1k",
        "x": 10,
        "y": 10,
        "rotation": 90,
    }
    assert body["pad_count"] == 2
    node = stored(board, "R9")
    assert [p.find("at").get_float(2) for p in node.find_all("pad")] == [90, 90]  # type: ignore[union-attr]
    assert node.find("path") is None


async def test_scn_pcb_029_place_on_back(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "place_footprint",
        board=board,
        footprint=RESISTOR,
        reference="R9",
        x=10,
        y=10,
        rotation=45,
        layer="B.Cu",
    )
    assert (body["layer"], body["rotation"]) == ("B.Cu", -45)
    node = stored(board, "R9")
    assert node.find("at").get_float(2) == -45  # type: ignore[union-attr]
    for pad in node.find_all("pad"):
        assert {a.value[:2] for a in pad.find("layers").atoms()} == {"B."}  # type: ignore[union-attr]
    assert any(a.raw == "mirror" for n in node.walk() if n.head == "justify" for a in n.atoms())


async def test_duplicate_reference_when_asked(tools: Tools, board: str) -> None:
    """KiCad's microwave demo has four board-only footprints all called POLY."""
    place: dict[str, Any] = {"footprint": RESISTOR, "reference": "R1", "x": 5, "y": 5}
    body = await tools.ok("place_footprint", board=board, **place, allow_duplicate_reference=True)
    assert body["reference"] == "R1"
    assert "duplicate_reference" in [w["code"] for w in body["warnings"]]
    found = [
        n for n in parse_file(Path(board)).root.find_all("footprint") if reference_of(n) == "R1"
    ]
    assert len(found) == 2
    assert body["uuid"] in {item_id(n) for n in found}
    error = await tools.fail("get_footprint_properties", board=board, reference="R1")
    assert error["kind"] == "ambiguous_target"
    await tools.ok("get_footprint_properties", board=board, uuid=body["uuid"])


async def test_scn_pcb_030_place_errors(tools: Tools, board: str) -> None:
    place: dict[str, Any] = {"footprint": RESISTOR, "reference": "R1", "x": 1, "y": 1}
    error = await refused(tools, board, "place_footprint", **place)
    assert (error["kind"], error["reason"]) == ("conflict", "reference_exists")
    place["reference"] = "R9"
    error = await refused(
        tools, board, "place_footprint", **{**place, "footprint": "okm_fixture:R_0805_typo"}
    )
    assert error["kind"] == "not_found"
    assert error["suggestions"] == ["R_0805"]
    error = await refused(tools, board, "place_footprint", **place, layer="In1.Cu")
    assert error["kind"] == "invalid_argument"
    body = await tools.ok("place_footprint", board=board, **{**place, "footprint": "Conn_01x03"})
    assert body["footprint"] == "okm_fixture:Conn_01x03"


async def test_bare_name_in_two_libraries_is_ambiguous(
    tools: Tools, board: str, tmp_path: Path
) -> None:
    project = Path(board).parent
    copy = project / "Other.pretty"
    copy.mkdir()
    source = project / "okm_fixture.pretty/R_0805.kicad_mod"
    (copy / source.name).write_bytes(source.read_bytes())
    table = parse_file(project / "fp-lib-table")
    uri = "${KIPRJMOD}/Other.pretty"
    row = f'(lib (name "Other") (type "KiCad") (uri "{uri}") (options "") (descr ""))'
    table.root.append(parse(row).root)
    (project / "fp-lib-table").write_bytes(table.to_bytes())
    error = await refused(
        tools, board, "place_footprint", footprint="R_0805", reference="R9", x=1, y=1
    )
    assert error["kind"] == "ambiguous_target"
    assert sorted(error["candidates"]) == ["Other:R_0805", RESISTOR]


async def test_scn_pcb_031_project_local_library(tools: Tools, board: str, tmp_path: Path) -> None:
    place: dict[str, Any] = {"footprint": RESISTOR, "reference": "R9", "x": 1, "y": 1}
    await tools.ok("place_footprint", board=board, **place)
    outside = tmp_path / "elsewhere" / "b.kicad_pcb"
    outside.parent.mkdir()
    outside.write_bytes(Path(board).read_bytes())
    error = await refused(tools, str(outside), "place_footprint", **{**place, "reference": "R8"})
    assert (error["kind"], error["what"]) == ("not_found", "library")


async def test_scn_pcb_065_kicad_9_round_trip(tools: Tools, tmp_path: Path) -> None:
    board = divider(tmp_path, 9)
    before = Path(board).read_text()
    await tools.ok("place_footprint", board=board, footprint=RESISTOR, reference="R9", x=10, y=10)
    after = Path(board).read_text()
    assert "(version 20241229)" in after
    start = after.index('"R9"')
    assert after[: after.rindex("(footprint", 0, start)].rstrip() in before
    await tools.ok("delete_footprint", board=board, reference="R9")
    assert Path(board).read_text() == before


@pytest.mark.parametrize(
    ("item", "capability"),
    [
        ('(point (at 0 0) (size 0.5) (layer "F.Fab"))', "fmt_fp_points"),
        (
            (
                "(fp_rect (start -1 -1) (end 1 1) (stroke (width 0.1) (type solid)) (fill hatch)"
                ' (layer "F.Fab"))'
            ),
            "fmt_hatched_fill",
        ),
    ],
)
async def test_kicad_10_library_footprint_on_a_kicad_9_board(
    tools: Tools, tmp_path: Path, item: str, capability: str
) -> None:
    board = divider(tmp_path, 9)
    library = Path(board).parent / "okm_fixture.pretty"
    text = (library / "R_0805.kicad_mod").read_text()
    end = text.rstrip().rindex(")")
    (library / "R_New.kicad_mod").write_text(
        text[:end].replace('"R_0805"', '"R_New"', 1) + f"  {item}\n)\n"
    )
    before = Path(board).read_bytes()
    error = await refused(
        tools, board, "place_footprint", footprint="okm_fixture:R_New", reference="R9", x=1, y=1
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", capability)
    assert Path(board).read_bytes() == before


async def test_scn_pcb_044_arrays(tools: Tools, board: str) -> None:
    grid: dict[str, Any] = {
        "footprint": RESISTOR,
        "x": 5,
        "y": 5,
        "columns": 3,
        "rows": 2,
        "column_spacing": 5,
        "row_spacing": 4,
        "reference_prefix": "R",
    }
    body = await tools.ok("place_footprint_array", board=board, **grid, reference_start=10)
    places = {f["reference"]: (f["x"], f["y"]) for f in body["footprints"]}
    assert list(places) == [f"R{n}" for n in range(10, 16)]
    assert (places["R13"], places["R12"]) == ((5, 9), (15, 5))
    error = await refused(
        tools, board, "place_footprint_array", **{**grid, "y": 50}, reference_start=14
    )
    assert (error["reason"], error["details"]) == ("reference_exists", ["R14", "R15"])
    body = await tools.ok("place_footprint_array", board=board, **{**grid, "y": 50})
    assert body["footprints"][0]["reference"] == "R3"
    circle = {"pattern": "circular", "x": 100, "y": 100, "count": 4, "radius": 10}
    body = await tools.ok("place_footprint_array", board=board, footprint=RESISTOR, **circle)
    assert [(f["x"], f["y"], f["rotation"]) for f in body["footprints"]] == [
        (110, 100, 0),
        (100, 90, 90),
        (90, 100, 180),
        (100, 110, -90),
    ]


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        ({"rows": 2}, "columns"),
        ({"columns": 2}, "column_spacing"),
        ({"columns": 2, "column_spacing": 0}, "column_spacing"),
        ({"columns": 1, "rows": 3}, "row_spacing"),
        ({"columns": 100000, "column_spacing": 1}, "columns"),
        ({"columns": 1, "radius": 4}, "radius"),
        ({"pattern": "circular", "count": 3}, "radius"),
        ({"pattern": "circular", "count": 3, "radius": 5, "angle_step": 360}, "angle_step"),
    ],
)
async def test_array_arguments(
    tools: Tools, board10: str, extra: dict[str, Any], field: str
) -> None:
    error = await refused(
        tools, board10, "place_footprint_array", footprint=RESISTOR, x=1, y=1, **extra
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", field)


async def test_scn_pcb_046_duplicate(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "duplicate_footprint", board=board, reference="R1", new_reference="R99", x=40, y=10
    )
    assert [w["code"] for w in body["warnings"]] == [
        "file_edit_not_in_editor",
        "copies_not_in_schematic",
    ]
    copy = await tools.ok("get_footprint_properties", board=board, reference="R99")
    assert (copy["footprint"], copy["symbol_path"], copy["value"]) == (RESISTOR, None, "10k")
    pads = await tools.ok("get_footprint_pads", board=board, reference="R99")
    assert [p["net"] for p in pads["pads"]] == ["/VIN", "/OUT"]
    body = await tools.ok(
        "duplicate_footprint", board=board, reference="R2", offset={"x": 2, "y": 0}, count=2
    )
    made = [(f["reference"], f["x"], f["rotation"]) for f in body["footprints"]]
    assert made == [("R3", 122, 180), ("R4", 124, 180)]
    error = await refused(
        tools, board, "duplicate_footprint", reference="R1", new_reference="R2", x=1, y=1
    )
    assert error["reason"] == "reference_exists"
    for wrong in ({}, {"x": 1}, {"x": 1, "y": 1, "count": 2}):
        error = await refused(tools, board, "duplicate_footprint", reference="R1", **wrong)
        assert error["kind"] == "invalid_argument"


# --- Moving -------------------------------------------------------------------------------------


async def test_scn_pcb_032_move_and_rotate(tools: Tools, board: str) -> None:
    body = await tools.ok("move_footprint", board=board, reference="R1", x=20, y=15, rotation=90)
    assert (body["x"], body["y"], body["rotation"], body["layer"]) == (20, 15, 90, "F.Cu")
    text = Path(board).read_text()
    await tools.ok("move_footprint", board=board, reference="R1", x=21, y=15)
    assert Path(board).read_text() == text.replace("(at 20 15 90)", "(at 21 15 90)")
    body = await tools.ok("rotate_footprint", board=board, reference="R1", rotation=270)
    assert body["rotation"] == -90
    assert stored(board, "R1").find("at").get(2) == "-90"  # type: ignore[union-attr]
    pads = await tools.ok("get_footprint_pads", board=board, reference="R1")
    assert [p["rotation"] for p in pads["pads"]] == [270, 270]
    for _ in range(2):
        body = await tools.ok("rotate_footprint", board=board, reference="R1", rotation=45)
        assert body["rotation"] == 45
    assert body["changed"] is False


async def test_scn_inv_pcb_035_relative_moves(tools: Tools, board: str) -> None:
    body = await tools.ok("move_footprint", board=board, reference="R1", dx=2, dy=-1)
    assert (body["x"], body["y"]) == (122, 99)
    near = {"reference": "J1"}
    body = await tools.ok("move_footprint", board=board, reference="R1", relative_to=near, x=5, y=0)
    assert (body["x"], body["y"]) == (115, 100)
    point = {"point": {"x": 1, "y": 2}}
    body = await tools.ok(
        "move_footprint", board=board, reference="R1", relative_to=point, x=1, y=1
    )
    assert (body["x"], body["y"]) == (2, 3)
    for wrong in (
        {"x": 1, "dx": 2},
        {},
        {"x": 1},
        {"relative_to": {"reference": "R1"}, "x": 1, "y": 1},
        {"relative_to": {}, "x": 1, "y": 1},
    ):
        error = await refused(tools, board, "move_footprint", reference="R1", **wrong)
        assert error["kind"] == "invalid_argument"


async def test_scn_pcb_008_locked_items(tools: Tools, board: str) -> None:
    await tools.ok("edit_footprint", board=board, reference="R1", locked=True)
    for tool, arguments in (
        ("move_footprint", {"reference": "R1", "x": 1, "y": 1}),
        ("rotate_footprint", {"reference": "R1", "rotation": 90}),
        ("flip_footprint", {"reference": "R1", "layer": "B.Cu"}),
        ("delete_footprint", {"reference": "R1"}),
        ("align_footprints", {"references": ["R1", "R2"], "axis": "x"}),
        (
            "set_footprint_placements",
            {"items": [{"reference": r, "x": 1, "y": 1} for r in ("R2", "R1")]},
        ),
    ):
        error = await refused(tools, board, tool, **arguments)
        assert (error["kind"], error["reasons"][0]["code"]) == ("plan_blocked", "locked_item")
    body = await tools.ok("edit_footprint", board=board, reference="R1", value="1k")
    assert (body["value"], body["locked"]) == ("1k", True)


async def test_scn_pcb_009_revision_conflict(tools: Tools, board: str) -> None:
    info = await tools.ok("get_board_info", board=board)
    Path(board).write_bytes(Path(board).read_bytes() + b"\n")
    error = await refused(
        tools,
        board,
        "move_footprint",
        reference="R1",
        x=1,
        y=1,
        expected_revision=info["revision"],
    )
    assert error["kind"] == "conflict"


async def test_scn_pcb_033_batch_placements(tools: Tools, board: str) -> None:
    good: dict[str, Any] = {"reference": "R1", "x": 1, "y": 2, "rotation": 90}
    error = await refused(
        tools,
        board,
        "set_footprint_placements",
        items=[good, {"reference": "ZZ9", "x": 0, "y": 0}, {"reference": "AA1", "x": 0, "y": 0}],
    )
    assert (error["kind"], error["missing"]) == ("not_found", ["AA1", "ZZ9"])
    items = [good, {"reference": "R2", "x": 3, "y": 4, "rotation": 30, "layer": "B.Cu"}]
    before = Path(board).read_bytes()
    dry = await tools.ok("set_footprint_placements", board=board, items=items, dry_run=True)
    assert Path(board).read_bytes() == before
    assert (dry["dry_run"], dry["changed"], dry["source"]) == (True, None, "saved_file")
    body = await tools.ok("set_footprint_placements", board=board, items=items)
    assert body["items"] == dry["items"]
    assert body["count"] == 2
    places = [(i["x"], i["y"], i["rotation"], i["layer"], i["flipped"]) for i in body["items"]]
    assert places == [(1, 2, 90, "F.Cu", False), (3, 4, 30, "B.Cu", True)]
    error = await refused(tools, board, "set_footprint_placements", items=[good, good])
    assert error["kind"] == "invalid_argument"
    uuid = body["items"][0]["uuid"]
    error = await refused(
        tools, board, "set_footprint_placements", items=[good, {"uuid": uuid, "x": 1, "y": 1}]
    )
    assert (error["field"], error["reason"]) == ("items[1].reference", "duplicate")


async def test_scn_pcb_034_flip(tools: Tools, board: str) -> None:
    before = await tools.ok("get_footprint_pads", board=board, reference="R1")
    local = [p.find("at").get_float(1) for p in stored(board, "R1").find_all("pad")]  # type: ignore[union-attr]
    body = await tools.ok("flip_footprint", board=board, reference="R1", layer="B.Cu")
    assert (body["previous_layer"], body["layer"], body["already_on_layer"]) == (
        "F.Cu",
        "B.Cu",
        False,
    )
    assert (body["x"], body["y"]) == (120, 100)
    node = stored(board, "R1")
    assert [p.find("at").get_float(1) for p in node.find_all("pad")] == [-y or 0 for y in local]  # type: ignore[union-attr, operator]
    again = await tools.ok("flip_footprint", board=board, reference="R1", layer="B.Cu")
    assert (again["already_on_layer"], again["changed"]) == (True, False)
    await tools.ok("flip_footprint", board=board, reference="R1", layer="F.Cu")
    after = await tools.ok("get_footprint_pads", board=board, reference="R1")
    assert after["pads"] == before["pads"]
    # KiCad leaves a model's transform alone when it flips, and so does the file route.
    model = '(model "a.step" (offset (xyz 0 1 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))'
    change(board, lambda root: footprint(root, "R1").append(parse(model).root))
    await tools.ok("flip_footprint", board=board, reference="R1", layer="B.Cu")
    flipped = stored(board, "R1").find("model")
    assert flipped is not None
    assert [xyz_of(flipped, h) for h in ("offset", "scale", "rotate")] == [
        (0, 1, 0),
        (1, 1, 1),
        (0, 0, 0),
    ]


async def test_scn_pcb_035_delete(tools: Tools, board: str) -> None:
    group = await tools.ok("group_footprints", board=board, references=["R1", "R2"], name="G")
    body = await tools.ok("delete_footprint", board=board, reference="R1")
    gone = body["deleted"]
    assert (gone["reference"], gone["footprint"], gone["x"]) == ("R1", RESISTOR, 120)
    assert gone["symbol_path"].startswith("/")
    listed = await tools.ok("list_footprints", board=board)
    assert [f["reference"] for f in listed["footprints"]] == ["J1", "R2"]
    assert gone["uuid"] not in Path(board).read_text()
    error = await refused(tools, board, "delete_footprint", reference="R1")
    assert error["kind"] == "not_found"
    await tools.ok("delete_footprint", board=board, reference="R2")
    assert group["group"]["uuid"] not in Path(board).read_text()


async def test_scn_pcb_045_align(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "align_footprints", board=board, references=["R1", "J1"], axis="y", value=30
    )
    assert [(f["reference"], f["x"], f["y"]) for f in body["footprints"]] == [
        ("J1", 110, 30),
        ("R1", 120, 30),
    ]
    three = ["R1", "R2", "J1"]
    await tools.ok("move_footprint", board=board, reference="R2", x=112, y=90)
    body = await tools.ok("align_footprints", board=board, references=three, axis="y")
    assert [f["y"] for f in body["footprints"]] == [50, 50, 50]
    equal = {"axis": "y", "align_to": "R1", "distribution": "equal"}
    body = await tools.ok("align_footprints", board=board, references=three, **equal)
    assert [f["x"] for f in body["footprints"]] == [110, 115, 120]
    pitch = {"axis": "x", "value": 5, "distribution": "spacing", "spacing": 2.5}
    body = await tools.ok("align_footprints", board=board, references=three, **pitch)
    assert [(f["x"], f["y"]) for f in body["footprints"]] == [(5, 50), (5, 52.5), (5, 55)]
    for wrong in (
        {"references": ["R1"]},
        {"references": ["R1", "R1"]},
        {"references": three, "value": 1, "align_to": "R1"},
        {"references": three, "distribution": "spacing"},
    ):
        error = await refused(tools, board, "align_footprints", axis="y", **wrong)
        assert error["kind"] == "invalid_argument"


# --- Editing ------------------------------------------------------------------------------------


async def test_scn_pcb_036_edit(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "edit_footprint", board=board, reference="R1", new_reference="R10", value="4k7"
    )
    assert body["changed_fields"] == ["Reference", "Value"]
    assert "reference_differs_from_schematic" in [w["code"] for w in body["warnings"]]
    found = await tools.ok("find_footprint", board=board, reference="R10")
    assert found["matches"][0]["value"] == "4k7"
    error = await refused(tools, board, "edit_footprint", reference="R10", new_reference="J1")
    assert (error["kind"], error["reason"]) == ("conflict", "reference_exists")
    body = await tools.ok("edit_footprint", board=board, reference="R10", fields={"MPN": "X"})
    assert body["fields"]["MPN"] == "X"
    info = await tools.ok("get_footprint_properties", board=board, reference="R10")
    field = next(f for f in info["fields"] if f["name"] == "MPN")
    assert (field["visible"], field["layer"], field["x"]) == (False, "F.Fab", 120)
    body = await tools.ok("edit_footprint", board=board, reference="R10", fields={"MPN": None})
    assert (body["changed_fields"], "MPN" in body["fields"]) == (["MPN"], False)
    for wrong in (
        {},
        {"new_reference": ""},
        {"fields": {"Value": "1"}},
        {"fields": {"Datasheet": None}},
    ):
        error = await refused(tools, board, "edit_footprint", reference="R10", **wrong)
        assert error["kind"] == "invalid_argument"


async def test_scn_pcb_038_attributes(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "set_footprint_attributes",
        board=board,
        reference="J1",
        mounting_type="through_hole",
        exclude_from_bom=True,
    )
    item = body["items"][0]
    assert item["changed"]
    info = await tools.ok("get_footprint_properties", board=board, reference="J1")
    assert info["attributes"] == {
        "mounting_type": "through_hole",
        "exclude_from_bom": True,
        "exclude_from_pos_files": False,
        "board_only": False,
        "dnp": False,
        "allow_missing_courtyard": False,
    }
    error = await refused(
        tools, board, "set_footprint_attributes", reference="J1", mounting_type="bogus"
    )
    assert error["kind"] == "invalid_argument"
    body = await tools.ok(
        "set_footprint_attributes", board=board, references=["R1", "R2"], dnp=True
    )
    assert [i["dnp"] for i in body["items"]] == [True, True]
    error = await refused(tools, board, "set_footprint_attributes", reference="J1")
    assert error["reason"] == "no_value"


async def test_scn_inv_pcb_036_overrides(tools: Tools, board: str) -> None:
    overrides = {"clearance": 0.5, "zone_connection": "solid", "paste_ratio": -0.1}
    body = await tools.ok(
        "set_footprint_attributes", board=board, reference="R1", overrides=overrides
    )
    found = body["items"][0]["overrides"]
    assert found == {"solder_mask_margin": None, "paste_margin": None, **overrides}
    body = await tools.ok(
        "set_footprint_attributes",
        board=board,
        reference="R1",
        overrides={"clearance": None, "zone_connection": None},
    )
    found = body["items"][0]["overrides"]
    assert (found["clearance"], found["zone_connection"]) == (None, "inherit")
    assert found["paste_ratio"] == -0.1
    error = await refused(
        tools, board, "set_footprint_attributes", reference="R1", overrides={"thermal_gap": 1}
    )
    assert error["kind"] == "unsupported_capability"


async def test_scn_inv_pcb_037_variants_and_jumpers(tools: Tools, tmp_path: Path) -> None:
    board = divider(tmp_path, 10)
    lite: dict[str, Any] = {"reference": "R1", "variant": "LITE", "dnp": True}
    error = await refused(tools, board, "set_footprint_attributes", **lite)
    assert (error["kind"], error["what"]) == ("not_found", "variant")

    def add_variant(root: Node) -> None:
        row = build("variants", build("variant", build("name", "LITE")))
        root.insert_before(next(iter(root.find_all("footprint"))), row)

    change(board, add_variant)
    body = await tools.ok("set_footprint_attributes", board=board, **lite)
    item = body["items"][0]
    assert (item["dnp"], item["variant_state"]) == (
        False,
        {
            "variant": "LITE",
            "dnp": True,
            "exclude_from_bom": False,
            "exclude_from_pos_files": False,
        },
    )
    body = await tools.ok(
        "set_footprint_attributes", board=board, reference="J1", jumper_pad_groups=[["1", "2"]]
    )
    assert body["items"][0]["jumper_pad_groups"] == [["1", "2"]]
    error = await refused(
        tools, board, "set_footprint_attributes", reference="J1", jumper_pad_groups=[["1", "9"]]
    )
    assert error["reason"] == "unknown_pad"
    old = divider(tmp_path / "nine", 9)
    error = await refused(tools, old, "set_footprint_attributes", **lite)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_variants")
    error = await refused(
        tools, old, "set_footprint_attributes", reference="J1", jumper_pad_groups=[["1", "2"]]
    )
    assert error["capability"] == "fmt_jumper_pins"


async def test_scn_pcb_039_groups(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "group_footprints", board=board, references=["R1", "J1", "R1"], name="PSU"
    )
    assert body["references"] == ["R1", "J1"]
    info = await tools.ok("get_footprint_properties", board=board, reference="J1")
    assert info["group"] == body["group"]
    error = await refused(tools, board, "group_footprints", references=["J1", "R2"], name="B")
    assert (error["reason"], error["groups"]) == ("already_grouped", {"J1": "PSU"})
    error = await refused(tools, board, "group_footprints", references=["R2", "X1"], name="B")
    assert (error["kind"], error["missing"]) == ("not_found", ["X1"])


async def test_scn_pcb_047_field_visibility(tools: Tools, board: str) -> None:
    hide: dict[str, Any] = {"field": "reference", "visible": False, "references": ["R1", "J1"]}
    body = await tools.ok("set_footprint_field_visibility", board=board, **hide)
    assert (body["field"], body["changed_count"], body["verified"]) == ("Reference", 2, True)
    body = await tools.ok("set_footprint_field_visibility", board=board, **hide)
    assert (body["already_count"], body["changed"]) == (2, False)
    hide["references"] = ["R1", "X1"]
    error = await refused(tools, board, "set_footprint_field_visibility", **hide)
    assert error["kind"] == "not_found"
    await tools.ok("edit_footprint", board=board, reference="R1", fields={"MPN": "X"})
    body = await tools.ok("set_footprint_field_visibility", board=board, field="MPN")
    assert (body["scope"], body["changed_footprints"]) == ("all", ["R1"])
    assert sorted(body["missing_field"]) == ["J1", "R2"]


async def test_scn_pcb_048_field_position(tools: Tools, board: str) -> None:
    await tools.ok("rotate_footprint", board=board, reference="R1", rotation=30)
    body = await tools.ok(
        "set_footprint_field_position",
        board=board,
        reference="R1",
        field="val",
        x=12,
        y=12,
        visible=False,
        size=0.8,
        layer="F.SilkS",
    )
    found = {k: body[k] for k in ("field", "x", "y", "visible", "size", "layer")}
    assert found == {
        "field": "Value",
        "x": pytest.approx(12, abs=2e-6),  # stored in the turned frame of the footprint
        "y": pytest.approx(12, abs=2e-6),
        "visible": False,
        "size": 0.8,
        "layer": "F.SilkS",
    }
    assert await where(tools, board, "R1") == (120, 100)
    for wrong in ({"x": 1}, {}, {"layer": "Edge.Cuts"}, {"layer": "nope"}):
        error = await refused(
            tools, board, "set_footprint_field_position", reference="R1", field="Value", **wrong
        )
        assert error["kind"] == "invalid_argument"
    error = await refused(
        tools, board, "set_footprint_field_position", reference="R1", field="Nope", visible=True
    )
    assert (error["kind"], error["what"]) == ("not_found", "field")


def user_text(
    text: str, uuid: str, x: float, y: float, layer: str = "F.SilkS", hidden: bool = False
) -> Node:
    """A footprint's own text, as KiCad writes it."""
    hide = " (hide yes)" if hidden else ""
    return parse(
        f'(fp_text user "{text}" (at {x} {y} 0) (layer "{layer}"){hide} (uuid "{uuid}") '
        "(effects (font (size 1 1) (thickness 0.15))))"
    ).root


K1, K2, K3 = (f"00000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))


def put_user_text(part: Node, text: Node) -> None:
    pad = part.find("pad")
    assert pad is not None
    part.insert_before(pad, text)


def add_user_texts(board: str) -> None:
    def edit(root: Node) -> None:
        for part, texts in (("R1", (("K", K1), ("x", K2))), ("R2", (("K", K3),))):
            for text, uuid in texts:
                put_user_text(footprint(root, part), user_text(text, uuid, 0, -1.8))

    change(board, edit)


async def test_user_text_on_one_instance(tools: Tools, board: str) -> None:
    """A footprint's own text moves on one placed footprint only (rebuild B16)."""
    add_user_texts(board)
    await tools.ok("rotate_footprint", board=board, reference="R1", rotation=90)
    body = await tools.ok(
        "set_footprint_field_position",
        board=board,
        reference="R1",
        user_text="K",
        x=121.2,
        y=99.3,
        layer="F.Fab",
        size=0.6,
        visible=False,
    )
    found = {k: body[k] for k in ("field", "user_text_uuid", "layer", "size", "visible")}
    assert found == {
        "field": "K",
        "user_text_uuid": K1,
        "layer": "F.Fab",
        "size": 0.6,
        "visible": False,
    }
    assert (body["x"], body["y"]) == (pytest.approx(121.2, abs=2e-6), pytest.approx(99.3, abs=2e-6))
    texts = {t.get(1): t for t in stored(board, "R1").find_all("fp_text")}
    at = texts["K"].find("at")
    assert at is not None
    assert (at.get_float(0), at.get_float(1)) != (0, -1.8)
    assert texts["x"].find("at").get_float(1) == -1.8  # type: ignore[union-attr]
    other = next(iter(stored(board, "R2").find_all("fp_text")))
    assert other.find("at").get_float(1) == -1.8  # type: ignore[union-attr]

    body = await tools.ok(
        "set_footprint_field_position", board=board, reference="R1", user_text_uuid=K2, mirror=True
    )
    assert (body["field"], body["mirrored"]) == ("x", True)

    for wrong, kind in (
        ({"user_text": "nope", "visible": True}, "not_found"),
        ({"user_text_uuid": K3, "visible": True}, "not_found"),
        ({"user_text": "K", "field": "Value", "visible": True}, "invalid_argument"),
        ({"visible": True}, "invalid_argument"),
    ):
        error = await refused(tools, board, "set_footprint_field_position", reference="R1", **wrong)
        assert error["kind"] == kind
    change(
        board,
        lambda root: put_user_text(footprint(root, "R1"), user_text("K", K3[:-1] + "9", 1, 1)),
    )
    error = await refused(
        tools, board, "set_footprint_field_position", reference="R1", user_text="K", size=2
    )
    assert error["kind"] == "ambiguous_target"
    assert len(error["candidates"]) == 2


def mirrored(text: Node) -> bool:
    return any(a.raw == "mirror" for n in text.walk() if n.head == "justify" for a in n.atoms())


async def test_field_mirror(tools: Tools, board: str) -> None:
    """A back-side field can be left unmirrored, as some boards have it (rebuild U5)."""
    await tools.ok("flip_footprint", board=board, reference="R1", layer="B.Cu")
    field = next(p for p in stored(board, "R1").find_all("property") if p.get(0) == "Reference")
    assert mirrored(field)
    body = await tools.ok(
        "set_footprint_field_position", board=board, reference="R1", field="ref", mirror=False
    )
    assert (body["field"], body["mirrored"], body["user_text_uuid"]) == ("Reference", False, None)
    field = next(p for p in stored(board, "R1").find_all("property") if p.get(0) == "Reference")
    assert not mirrored(field)
    body = await tools.ok(
        "set_footprint_field_position", board=board, reference="R1", field="ref", mirror=True
    )
    assert body["mirrored"] is True


# --- Reading ------------------------------------------------------------------------------------


async def test_scn_pcb_040_find(tools: Tools, board: str) -> None:
    for reference, value in (("R10", "10k"), ("R11", "110K")):
        await tools.ok(
            "place_footprint",
            board=board,
            footprint=RESISTOR,
            reference=reference,
            value=value,
            x=1,
            y=1,
        )

    async def find(**criteria: Any) -> list[str]:
        body = await tools.ok("find_footprint", board=board, **criteria)
        assert body["match_count"] == len(body["matches"])
        return [m["reference"] for m in body["matches"]]

    assert await find(value="10k", match="contains") == ["R1", "R10", "R11"]
    assert await find(reference="R1") == ["R1"]
    assert await find(reference="r1*", match="glob", value="10k") == ["R1", "R10"]
    assert await find(footprint="R_0805", reference="R2") == ["R2"]
    assert await find(reference="Q1") == []
    error = await refused(tools, board, "find_footprint")
    assert error["kind"] == "invalid_argument"


async def test_scn_pcb_041_list_with_region(tools: Tools, board: str) -> None:
    async def listed(**options: Any) -> list[str]:
        body = await tools.ok("list_footprints", board=board, **options)
        return [f["reference"] for f in body["footprints"]]

    region = {"x1": 130, "y1": 101, "x2": 115, "y2": 99}
    assert await listed(region=region) == ["R1"]
    pad = {"x1": 109, "y1": 102, "x2": 111, "y2": 103}  # only pad 2 of J1 is in here
    assert await listed(region=pad) == []
    assert await listed(region=pad, match_pad_centers=True) == ["J1"]
    assert await listed(layer="B.Cu") == []
    body = await tools.ok("list_footprints", board=board, include_pads=True)
    connector = body["footprints"][0]
    assert [(p["number"], p["net"]) for p in connector["pads"]] == [
        ("1", "/VIN"),
        ("2", "/OUT"),
        ("3", "/GND"),
    ]
    assert connector["bbox"]["x_min"] < 110 < connector["bbox"]["x_max"]
    assert connector["symbol_path"]


async def test_scn_pcb_042_pads(tools: Tools, board: str) -> None:
    body = await tools.ok("get_footprint_pads", board=board, reference="R1")
    assert [(p["number"], p["net"]) for p in body["pads"]] == [("1", "/VIN"), ("2", "/OUT")]
    assert body["footprint_position"] == {"x": 120, "y": 100}
    pad = body["pads"][0]
    assert (pad["pad_type"], pad["drill"], pad["padstack_mode"]) == ("smd", None, "normal")
    assert pad["copper_layers"] == []
    body = await tools.ok("get_pad", board=board, reference="J1", pad="3")
    assert (body["pad"]["net"], body["same_number_count"], body["pads"]) == ("/GND", 1, [])
    assert body["pad"]["pad_type"] == "through_hole"
    assert {"F.Cu", "B.Cu", "F.Mask", "B.Mask"} <= set(body["pad"]["layers"])
    error = await refused(tools, board, "get_pad", reference="R1", pad="99")
    assert (error["kind"], error["available"]) == ("not_found", ["1", "2"])
    body = await tools.ok("get_net_pads", board=board, net="/OUT")
    assert [(p["reference"], p["number"]) for p in body["pads"]] == [
        ("J1", "2"),
        ("R1", "2"),
        ("R2", "1"),
    ]
    body = await tools.ok("get_net_pads", board=board, net="/NOPE")
    assert (body["pad_count"], body["warnings"][0]["code"]) == (0, "net_has_no_pads")
    await tools.ok("place_footprint", board=board, footprint=RESISTOR, reference="R9", x=1, y=1)
    body = await tools.ok("get_footprint_pads", board=board, references=["R9"])
    assert [p["net"] for p in body["pads"]] == ["", ""]
    body = await tools.ok("get_footprint_pads", board=board)
    assert (body["pad_count"], body["footprint_position"]) == (9, None)


async def test_unreadable_net_is_null(tools: Tools, tmp_path: Path) -> None:
    board = divider(tmp_path, 9)

    def break_net(root: Node) -> None:
        pad = next(iter(footprint(root, "R1").find_all("pad")))
        pad.remove(pad.find("net"))  # type: ignore[arg-type]
        pad.append(build("net", 77))

    change(board, break_net)
    body = await tools.ok("get_pad", board=board, reference="R1", pad="1")
    assert body["pad"]["net"] is None


async def test_scn_pcb_043_properties_and_geometry(tools: Tools, board: str) -> None:
    info = await tools.ok("get_footprint_properties", board=board, reference="R1")
    assert info["attributes"]["mounting_type"] == "smd"
    assert [f["name"] for f in info["fields"]][:2] == ["Reference", "Value"]
    assert (info["pad_count"], info["group"]) == (2, None)
    body = await tools.ok("get_footprint_geometry", board=board, references=["R1"])
    shape = body["geometries"][0]
    if shape["fab_bbox"] is not None:
        assert (shape["body_bbox"], shape["body_source"]) == (shape["fab_bbox"], "fab")
    assert shape["courtyard_bbox"] == info["courtyard_bbox"]
    assert shape["raw_bbox"] == info["bbox"]
    assert shape["pads_bbox"]["width"] == pytest.approx(3, abs=1)
    everything = await tools.ok("get_footprint_geometry", board=board)
    assert everything["count"] == 3
    error = await refused(tools, board, "get_footprint_geometry", references=["R1", "X1"])
    assert error["missing"] == ["X1"]


def _area(points: list[dict[str, float]]) -> float:
    pairs = zip(points, [*points[1:], points[0]], strict=True)
    return abs(sum(a["x"] * b["y"] - b["x"] * a["y"] for a, b in pairs)) / 2


async def test_scn_inv_pcb_038_pad_polygons(tools: Tools, board: str) -> None:
    def reshape(root: Node) -> None:
        first, second = footprint(root, "R1").find_all("pad")
        first.set(2, "rect")
        second.set(2, "roundrect")
        for old in second.find_all("roundrect_rratio"):
            second.remove(old)
        second.append(build("roundrect_rratio", 0.25))

    change(board, reshape)
    await tools.ok("rotate_footprint", board=board, reference="R1", rotation=30)
    body = await tools.ok(
        "get_footprint_pads", board=board, reference="R1", include_polygons=True, layers=["F.Cu"]
    )
    square, rounded = body["pads"]
    w, h = square["size"]["x"], square["size"]["y"]
    assert len(square["polygons"]["F.Cu"]) == 4
    assert _area(square["polygons"]["F.Cu"]) == pytest.approx(w * h, abs=1e-4)
    exact = w * h - (4 - math.pi) * (0.25 * min(w, h)) ** 2
    assert _area(rounded["polygons"]["F.Cu"]) == pytest.approx(exact, rel=0.005)
    error = await refused(tools, board, "get_footprint_pads", reference="R1", layers=["F.Cu"])
    assert error["field"] == "layers"


async def test_layer_presence_follows_the_connections(tools: Tools, board10: str) -> None:
    def trim(root: Node) -> None:
        for pad in footprint(root, "J1").find_all("pad"):
            pad.set_child("remove_unused_layers", True)
            pad.set_child("keep_end_layers", False)

    change(board10, trim)
    body = await tools.ok(
        "get_footprint_pads", board=board10, references=["J1", "R1"], layer_presence=True
    )
    # Tracks on the front reach every pad of J1; nothing is on the back.
    assert [p["present_on"] for p in body["pads"]] == [["F.Cu"]] * 5


async def test_footprint_selection(tools: Tools, board: str) -> None:
    for wrong in ({}, {"reference": "R1", "uuid": "x"}):
        error = await refused(tools, board, "get_footprint_properties", **wrong)
        assert error["kind"] == "invalid_argument"
    change(board, lambda root: _rename(root, "R2", "R1"))
    error = await refused(tools, board, "get_footprint_properties", reference="R1")
    assert error["kind"] == "ambiguous_target"
    assert {"uuid", "reference", "footprint", "x", "y", "layer"} <= error["candidates"][0].keys()
    uuid = error["candidates"][1]["uuid"]
    body = await tools.ok("get_footprint_properties", board=board, uuid=uuid)
    assert body["uuid"] == uuid


def _rename(root: Node, old: str, new: str) -> None:
    prop = next(p for p in footprint(root, old).find_all("property") if p.get(0) == "Reference")
    prop.set(1, new)
