# SPDX-License-Identifier: Apache-2.0
"""Edits of library footprints: the change is made, and no other byte moves."""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools

from .conftest import World

VERSIONS = {10: 20260206, 9: 20241229}
# Written by hand, with number forms, an unknown token and spacing KiCad itself would not write.
SAMPLE = """\
(footprint "Sample"
  (version %d)
  (generator "someone")
  (layer "F.Cu")
  (descr "A \\"quoted\\" text")
  (tags "old tags")
  (property "Reference" "REF**" (at 0 -2 0) (layer "F.SilkS") (uuid "a-ref")
    (effects (font (size 1 1) (thickness 0.15))))
  (property "Value" "Sample" (at 0 2 0) (layer "F.Fab") (uuid "a-val")
    (effects (font (size 1 1) (thickness 0.15))))
  (attr smd)
  (future_token  1.50 (nested "x"))
  (fp_line (start -1.0 -1) (end 1 -1) (stroke (width 0.12) (type solid))
    (layer "F.SilkS") (uuid "s1"))
  (fp_line (start -1 1) (end 1 1) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "s2"))
  (fp_line (start -1 0) (end 1 0) (stroke (width 0.10) (type solid)) (layer "F.Fab") (uuid "f1"))
  (fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.SilkS") (uuid "t1") (effects (font (size 1 1))))
  (pad "1" smd oval (at -1.50 0) (size 1 2.0) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "p1"))
  (pad "2" thru_hole rect
    (at 1.5e0 -5e-1 45)
    (size 2 2)
    (drill 1 (offset 0.1 0))
    (layers "*.Cu" "*.Mask")
    (remove_unused_layers no)
    (uuid "p2")
  )
  (pad "3" smd rect (at 0 3) (size 1 1) (layers "F.Cu" "F.Mask") (uuid "p3"))
  (pad "3" smd rect (at 0 5) (size 1 1) (layers "F.Cu" "F.Mask") (uuid "p4"))
  (embedded_fonts no)
)
"""


class Footprint:
    def __init__(self, tools: Tools, path: Path, text: str) -> None:
        self.tools, self.path = tools, path
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode())

    @property
    def text(self) -> str:
        return self.path.read_bytes().decode()

    @property
    def flat(self) -> str:
        """The text on one line, for checks that don't care about layout."""
        return re.sub(r"\s+(?=\))", "", " ".join(self.text.split()))

    @property
    def root(self) -> Node:
        return parse(self.text).root

    def node(self, uuid: str) -> Node:
        return next(n for n in self.root.nodes() if n.value_of("uuid") == uuid)

    async def edit(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Run a tool, and check that only whole lines it meant to touch differ."""
        before = self.text
        result = await self.tools.ok(tool, footprint=str(self.path), **arguments)
        self.changes = [
            line
            for line in difflib.ndiff(before.splitlines(True), self.text.splitlines(True))
            if line[0] in "+-"
        ]
        assert result["changed"] is bool(self.changes)
        return result

    async def refused(self, tool: str, **arguments: Any) -> dict[str, Any]:
        before = self.text
        error = await self.tools.fail(tool, footprint=str(self.path), **arguments)
        assert self.text == before
        return error


@pytest.fixture
def sample(tools: Tools, tmp_path: Path) -> Footprint:
    return Footprint(tools, tmp_path / "L.pretty/Sample.kicad_mod", SAMPLE % VERSIONS[10])


@pytest.fixture
def sample9(tools: Tools, tmp_path: Path) -> Footprint:
    return Footprint(tools, tmp_path / "L9.pretty/Sample.kicad_mod", SAMPLE % VERSIONS[9])


PAD, GRAPHICS = "edit_footprint_pad", "set_footprint_graphics"
METADATA, MODELS = "set_footprint_metadata", "set_footprint_models"


# Pads


async def test_scn_sc_lib_061(sample: Footprint) -> None:
    result = await sample.edit(PAD, pad="1", shape="roundrect", width=1.5)
    (pad,) = result["pads"]
    assert (pad["shape"], pad["size"], pad["roundrect_rratio"]) == (
        "roundrect",
        {"w": 1.5, "h": 2},
        0.25,
    )
    assert len(sample.changes) == 2
    new = sample.changes[1]
    assert '(pad "1" smd roundrect (at -1.50 0) (size 1.5 2.0) (layers' in new
    assert new.endswith('(roundrect_rratio 0.25) (uuid "p1"))\n')
    back = await sample.edit(PAD, pad=1, shape="oval")
    assert back["pads"][0]["roundrect_rratio"] is None
    assert "rratio" not in sample.text
    same = await sample.edit(PAD, pad="1", shape="oval", x=-1.5, rotation=0)
    assert not same["changed"]
    assert same["revision"] == back["revision"]


async def test_scn_sc_lib_062(sample: Footprint) -> None:
    one = await sample.edit(PAD, pad="3", new_number=4)
    assert (one["matched_count"], one["updated_count"]) == (1, 1)
    assert [n.get(0) for n in sample.root.find_all("pad")] == ["1", "2", "4", "3"]
    await sample.edit(PAD, pad="4", new_number="3")
    both = await sample.edit(PAD, pad="3", new_number="4", match_all=True)
    assert both["matched_count"] == 2
    assert [p["number"] for p in both["pads"]] == ["4", "4"]
    assert len(sample.changes) == 4


async def test_scn_sc_lib_063(sample: Footprint) -> None:
    before = sample.text
    solid = await sample.edit(PAD, pad="1", zone_connect="solid")
    assert solid["zone_connect"] == "solid"
    assert "(zone_connect 2)" in sample.changes[1]
    removed = await sample.edit(PAD, pad="1", zone_connect="inherited")
    assert removed["zone_connect"] == "inherited"
    assert sample.text == before
    error = await sample.refused(PAD, pad="1", zone_connect="thermal_relief")
    assert (error["kind"], error["field"]) == ("invalid_argument", "zone_connect")
    await sample.edit(PAD, pad="3", zone_connect="none")
    mixed = await sample.edit(PAD, pad="3", match_all=True, width=2)
    assert mixed["zone_connect"] == ["none", "inherited"]


async def test_scn_sc_lib_064(sample: Footprint) -> None:
    error = await sample.refused(PAD, pad="99", x=1)
    assert (error["kind"], error["field"]) == ("not_found", "pad")
    moved = await sample.edit(PAD, pad="2", x=-0.25)
    assert (moved["pads"][0]["x"], moved["pads"][0]["y"]) == (-0.25, -0.5)
    assert moved["pads"][0]["rotation"] == 45
    assert sample.changes[1] == "+     (at -0.25 -5e-1 45)\n"
    turned = await sample.edit(PAD, pad="2", rotation=-90, drill={"w": 1, "h": 1.5})
    assert turned["pads"][0]["rotation"] == 270
    assert "(drill oval 1 1.5 (offset 0.1 0))" in sample.flat


async def test_pad_argument_errors(sample: Footprint, world: World) -> None:
    for field, arguments in {
        "pad": {"pad": "1"},
        "roundrect_rratio": {"pad": "1", "roundrect_rratio": 0},
        "drill": {"pad": "1", "drill": 1},
        "shape": {"pad": "1", "shape": "star"},
        "chamfer": {"pad": "1", "shape": "chamfered_rect"},
        "trapezoid_delta": {"pad": "1", "shape": "rect", "trapezoid_delta": {"x": 0.1, "y": 0}},
        "padstack": {"pad": "1", "padstack": {"mode": "custom"}},
        "padstack.layers": {"pad": "2", "padstack": {"mode": "custom", "layers": {"Inner": STACK}}},
        "hole.height": {"pad": "2", "hole": {"width": 1, "height": 2}},
        "hole.plated": {"pad": "2", "pad_type": "smd", "hole": {"width": 1, "plated": True}},
        "layers": {"pad": "1", "pad_type": "aperture", "layers": ["F.Cu"]},
        "width": {"pad": "1", "action": "add", "x": 0, "y": 0, "shape": "rect"},
        "match_all": {"pad": "1", "action": "add", "match_all": True},
        "renumber": {"action": "renumber"},
        "push_to": {"pad": "1", "action": "push_properties"},
        "x": {"pad": "1", "action": "delete", "x": 0},
    }.items():
        error = await sample.refused(PAD, **arguments)
        assert (error["kind"], error["field"]) == ("invalid_argument", field), arguments
    error = await sample.refused(PAD, x=1)
    assert error["field"] == "pad"


async def test_footprint_argument(tools: Tools, sample: Footprint, world: World) -> None:
    library = sample.path.parent
    world.table(world.config / "fp-lib-table", [("Lib", str(library))])
    result = await tools.ok(PAD, footprint="Lib:Sample", pad="1", width=1.25)
    assert result["path"] == str(sample.path.resolve())
    assert "(size 1.25 2.0)" in sample.text
    world.table(world.project / "fp-lib-table", [("Mine", "${KIPRJMOD}/../L.pretty")])
    project = str(world.project)
    assert (await tools.ok(PAD, footprint="Mine:Sample", pad="1", width=1, project=project))[
        "changed"
    ]
    outside = Path("/usr/share/x.pretty/a.kicad_mod")
    for footprint, kind in (
        ("Lib:None", "not_found"),
        (str(library / "none.kicad_mod"), "not_found"),
        ("Sample", "invalid_argument"),
        (str(library), "invalid_argument"),
        (str(outside), "path_not_allowed"),
    ):
        assert (await tools.fail(PAD, footprint=footprint, pad="1", width=1))["kind"] == kind
    for text, kind in (
        ("(module x (layer F.Cu))", "invalid_argument"),
        ("(kicad_sym)", "invalid_argument"),
        ('(footprint "x" (version 20221018))', "unsupported_capability"),
        ("(footprint", "invalid_argument"),
    ):
        sample.path.write_text(text)
        assert (await sample.refused(PAD, pad="1", width=1))["kind"] == kind


async def test_crlf_and_kicad_lock(tools: Tools, tmp_path: Path) -> None:
    text = (SAMPLE % VERSIONS[10]).replace("\n", "\r\n")
    sample = Footprint(tools, tmp_path / "L.pretty/Sample.kicad_mod", text)
    await sample.edit(METADATA, net_tie_pad_groups=["1, 2"])
    assert sample.changes == ['+   (net_tie_pad_groups "1, 2")\r\n']
    (sample.path.parent / "~Sample.kicad_mod.lck").write_text("{}")
    error = await sample.refused(PAD, pad="1", width=3)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")


STACK = {"shape": "circle", "width": 1, "height": 1}


async def test_scn_sc_inv_lib_030(sample: Footprint) -> None:
    new: dict[str, Any] = {"shape": "rect", "pad_type": "smd", "width": 0.5, "height": 1}
    array = {"count": 4, "pitch": {"x": 1.27, "y": 0}}
    added = await sample.edit(PAD, action="add", pad="10", x=2, y=5, **new, array=array)
    assert added["added"] == ["10", "11", "12", "13"]
    assert [round(p["x"], 6) for p in added["pads"]] == [2, 3.27, 4.54, 5.81]
    assert len(sample.changes) == 4 * len(sample.changes) // 4
    assert all(c[0] == "+" for c in sample.changes)
    result = await sample.edit(PAD, action="renumber", renumber={"order": "position_rows"})
    # Top to bottom, left to right; the two pads numbered 3 stay together at the first one's place.
    assert result["renumbered"] == {
        "2": "1",
        "1": "2",
        "3": "3",
        "10": "4",
        "11": "5",
        "12": "6",
        "13": "7",
    }
    assert result["matched_count"] == 8
    deleted = await sample.edit(PAD, action="delete", pad="6")
    assert deleted["deleted"] == ["6"]
    assert deleted["pads"] == []
    assert len(list(sample.root.find_all("pad"))) == 7


@pytest.mark.parametrize(
    ("array", "names"),
    [
        ({"count": 5, "columns": 3}, ["1", "2", "3", "4", "5"]),
        ({"count": 5, "rows": 2, "numbering": "rows_then_columns"}, ["1", "3", "5", "2", "4"]),
        ({"count": 4, "columns": 2, "numbering": "bga", "start": "H9"}, ["H9", "H10", "J9", "J10"]),
        ({"count": 3, "rows": 3, "numbering": "bga", "start": "W1"}, ["W1", "Y1", "AA1"]),
        ({"count": 2, "start": 7}, ["7", "8"]),
    ],
)
async def test_pad_arrays(sample: Footprint, array: dict[str, Any], names: list[str]) -> None:
    result = await sample.edit(
        PAD,
        action="add",
        pad="1",
        x=0,
        y=0,
        shape="circle",
        pad_type="thru_hole",
        width=1,
        height=1,
        drill=0.5,
        array={"pitch": {"x": 2, "y": 3}, **array},
    )
    assert result["added"] == names
    if "columns" in array:
        assert (result["pads"][-1]["x"], result["pads"][-1]["y"]) == (2, 3)


async def test_renumber_keeps_groups_together(sample: Footprint) -> None:
    await sample.edit(METADATA, net_tie_pad_groups=["1, 3"], jumper_pad_groups=[["1", "2"]])
    options = {"start": 2, "step": 2, "prefix": "A", "order": "current_number", "skip": [4, "A8"]}
    result = await sample.edit(PAD, action="renumber", renumber=options)
    assert result["renumbered"] == {"1": "A2", "2": "A6", "3": "A10"}
    assert '(net_tie_pad_groups "A2, A10")' in sample.text
    assert '(jumper_pad_groups ("A2" "A6"))' in sample.flat


async def test_push_properties(sample: Footprint) -> None:
    await sample.edit(PAD, pad="3", shape="roundrect", width=3, zone_connect="none")
    result = await sample.edit(PAD, action="push_properties", pad="3", push_to=[3, "2"])
    pads = {p["uuid"]: p for p in result["pads"]}
    assert set(pads) == {"p2", "p4"}
    for pad in pads.values():
        assert (pad["type"], pad["shape"], pad["size"]["w"]) == ("smd", "roundrect", 3)
        assert pad["zone_connect"] == "none"
        assert pad["drill"] is None
    assert (pads["p2"]["number"], pads["p2"]["rotation"], pads["p2"]["x"]) == ("2", 45, 1.5)
    again = await sample.edit(PAD, action="push_properties", pad="3", push_to="same_shape")
    assert not again["changed"]
    assert again["updated_count"] == 2
    error = await sample.refused(PAD, action="push_properties", pad="3", push_to=["77"])
    assert error["kind"] == "not_found"


async def test_scn_sc_inv_lib_031(sample: Footprint, sample9: Footprint) -> None:
    inner = {"mode": "front_inner_back", "layers": {"inner": STACK}}
    machining = {"front": {"mode": "counterbore", "diameter": 2, "depth": 0.5}}
    for footprint in (sample, sample9):
        await footprint.edit(PAD, pad="2", padstack=inner, fabrication_property="testpoint")
        pad = footprint.node("p2")
        stack = pad.find("padstack")
        assert stack is not None
        assert pad.value_of("property") == "pad_prop_testpoint"
        layers = {n.get(0): n for n in stack.find_all("layer")}
        assert layers["Inner"].value_of("shape") == "circle"
        assert layers["B.Cu"].value_of("shape") == "rect"  # the front's
    await sample.edit(PAD, pad="2", post_machining=machining)
    front = sample.node("p2").find("front_post_machining")
    assert front is not None
    assert front.get(0) == "counterbore"
    assert front.value_of("depth") == "0.5"
    await sample.edit(PAD, pad="2", post_machining={"front": None}, padstack={"mode": "normal"})
    assert "machining" not in sample.text
    assert "padstack" not in sample.text
    for capability, change in {
        "fmt_pad_post_machining": {"post_machining": machining},
        "fmt_backdrill": {
            "backdrill": {"side": "both", "diameter": 1.5, "must_cut_layer": "In2.Cu"}
        },
        "fmt_pad_die_delay": {"die_delay": 3},
        "fmt_pad_pressfit": {"fabrication_property": "pressfit"},
    }.items():
        error = await sample9.refused(PAD, pad="2", **change)
        assert (error["kind"], error["capability"], error["required_version"]) == (
            "unsupported_capability",
            capability,
            "10.0",
        )
        assert (await sample.edit(PAD, pad="2", **change))["changed"]


async def test_pad_types_shapes_and_overrides(sample: Footprint) -> None:
    (pad,) = (await sample.edit(PAD, pad="2", pad_type="smd"))["pads"]
    assert (pad["type"], pad["layers"]) == ("smd", ["F.Cu", "F.Paste", "F.Mask"])
    assert "(drill (offset 0.1 0))" in sample.flat
    assert "unused" not in sample.text
    hole = {"shape": "oval", "width": 0.8, "height": 1.2, "offset": {"x": 0, "y": 0}}
    (pad,) = (await sample.edit(PAD, pad="2", hole={**hole, "plated": False}))["pads"]
    assert (pad["type"], pad["layers"]) == ("np_thru_hole", ["*.Cu", "*.Mask"])
    assert pad["drill"] == {"shape": "oval", "w": 0.8, "h": 1.2, "offset": {"x": 0, "y": 0}}
    (pad,) = (await sample.edit(PAD, pad="1", pad_type="aperture"))["pads"]
    assert (pad["type"], pad["layers"]) == ("smd", ["F.Paste"])
    (pad,) = (await sample.edit(PAD, pad="1", layers=["B.Mask", "B.Cu"]))["pads"]
    assert pad["layers"] == ["B.Cu", "B.Mask"]

    corners = ["top_left", "bottom_right"]
    await sample.edit(PAD, pad="1", chamfer={"ratio": 0.2, "corners": corners})
    assert "(roundrect_rratio 0) (chamfer_ratio 0.2) (chamfer top_left bottom_right)" in sample.text
    (pad,) = (await sample.edit(PAD, pad="1", shape="roundrect"))["pads"]
    assert pad["roundrect_rratio"] == 0.25
    assert "chamfer" not in sample.text
    await sample.edit(PAD, pad="1", trapezoid_delta={"x": 0.1, "y": 0})
    assert "trapezoid" in sample.text
    assert "(rect_delta 0.1 0)" in sample.text
    line = {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 2, "y": 0}, "stroke_width": 1}
    await sample.edit(PAD, pad="1", custom_shape={"anchor": "circle", "primitives": [line]})
    node = sample.node("p1")
    assert node.get(2) == "custom"
    assert node.find("rect_delta") is None
    options, primitives = node.find("options"), node.find("primitives")
    assert options is not None
    assert options.value_of("anchor") == "circle"
    assert primitives is not None
    assert primitives.find("gr_line") is not None

    overrides = {"clearance": 0.2, "paste_ratio": -0.1, "thermal_spoke_angle": 45}
    await sample.edit(PAD, pad="1", overrides=overrides, die_length=2)
    node = sample.node("p1")
    assert node.value_of("solder_paste_margin_ratio") == "-0.1"
    assert node.value_of("thermal_bridge_angle") == "45"
    assert node.value_of("die_length") == "2"
    await sample.edit(PAD, pad="1", overrides={"clearance": None}, die_length=0)
    node = sample.node("p1")
    assert node.find("clearance") is node.find("die_length") is None
    assert node.find("solder_paste_margin_ratio") is not None


# Graphics

SQUARE = [{"x": x, "y": y} for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]
POLY = {"type": "poly", "points": SQUARE, "stroke_width": 0.1, "fill": "solid"}


async def test_scn_sc_lib_065(sample: Footprint) -> None:
    fab = next(line for line in sample.text.splitlines() if '"f1"' in line)
    result = await sample.edit(GRAPHICS, layer="F.SilkS", mode="replace", graphics=[POLY])
    assert (result["matched_count"], result["added_count"]) == (2, 1)
    assert sample.node(result["item_ids"][0]).head == "fp_poly"
    assert [c[0] for c in sample.changes].count("-") == 3  # one of them is on two lines
    assert fab in sample.text
    assert '"t1"' in sample.text
    result = await sample.edit(GRAPHICS, layer="F.SilkS", mode="delete")
    assert (result["matched_count"], result["item_ids"]) == (1, [])
    for arguments in (
        {"mode": "delete", "graphics": [POLY]},
        {"mode": "append"},
        {"mode": "append", "graphics": []},
        {"mode": "append", "graphics": [{**POLY, "points": SQUARE[:2]}]},
        {"mode": "append", "graphics": [{**POLY, "colour": "red"}]},
        {"mode": "append", "graphics": [POLY], "uuids": ["s1"]},
        {"mode": "append", "graphics": [POLY], "layer": "Silk"},
    ):
        error = await sample.refused(GRAPHICS, **{"layer": "F.SilkS", **arguments})
        assert error["kind"] == "invalid_argument"


async def test_scn_sc_lib_066(sample: Footprint) -> None:
    group = '  (group "" (uuid "g") (members "s2"))\n  (embedded_fonts no)'
    sample.path.write_text(sample.text.replace("  (embedded_fonts no)", group))
    error = await sample.refused(GRAPHICS, layer="F.SilkS", mode="replace", graphics=[POLY])
    assert (error["kind"], error["reason"]) == ("conflict", "grouped_item")
    only = await sample.edit(GRAPHICS, layer="F.SilkS", mode="delete", uuids=["s1"])
    assert only["matched_count"] == 1


async def test_scn_sc_lib_067(
    sample: Footprint, tools: Tools, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = (await sample.edit(PAD, pad="1", width=1.1))["revision"]
    await sample.edit(PAD, pad="1", width=1.2)
    for tool, arguments in (
        (PAD, {"pad": "1", "width": 2}),
        (GRAPHICS, {"layer": "F.SilkS", "mode": "delete"}),
        (METADATA, {"description": "x"}),
        (MODELS, {"mode": "append", "models": [{"path": "a.step"}]}),
    ):
        error = await sample.refused(tool, expected_revision=old, **arguments)
        assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")

    # Someone saves the file between our read and our write.
    from open_kicad_mcp.kicad import footprint_edit

    write = footprint_edit.write_document

    def late(path: Path, data: bytes, **options: Any) -> str:
        path.write_text(path.read_text().replace("old tags", "theirs"))
        return write(path, data, **options)

    monkeypatch.setattr(footprint_edit, "write_document", late)
    error = await tools.fail(METADATA, footprint=str(sample.path), description="mine")
    assert error["kind"] == "conflict"
    assert "theirs" in sample.text
    assert "mine" not in sample.text


AT: dict[str, Any] = {"x": 1, "y": 2}
EVERY_GRAPHIC: list[dict[str, Any]] = [
    {"type": "line", "start": AT, "end": {"x": 3, "y": 2}, "stroke_width": 0.1},
    {
        "type": "arc",
        "start": {"x": 0, "y": 0},
        "mid": {"x": 1, "y": 1},
        "end": {"x": 2, "y": 0},
        "stroke_width": 0.1,
    },
    {"type": "rect", "start": AT, "end": {"x": 3, "y": 4}, "stroke_width": 0, "fill": "solid"},
    {"type": "circle", "center": AT, "radius": 0.5, "stroke_width": 0.1},
    POLY,
    {"type": "text", "text": 'a "b"', **AT, "bold": True, "justify": "left", "knockout": True},
    {"type": "textbox", "start": AT, "end": {"x": 9, "y": 6}, "text": "box"},
    {
        "type": "table",
        "origin": AT,
        "column_widths": [5, 6],
        "row_heights": [3],
        "cells": [["a", "b"]],
    },
    *(
        {"type": "dimension", "kind": kind, "points": [AT, {"x": 6, "y": 3}]}
        for kind in ("aligned", "orthogonal", "radial", "leader", "center")
    ),
    {
        "type": "rule_area",
        "outline": SQUARE,
        "keep_out": {"tracks": True, "vias": True},
        "layers": ["F.Cu", "B.Cu"],
    },
]
BARCODES: list[dict[str, Any]] = [
    {"type": "barcode", "kind": kind, "text": "12345", "size": 8, **AT}
    for kind in ("code39", "code128", "datamatrix", "qr", "micro_qr")
]


async def test_scn_sc_inv_lib_032(sample: Footprint, tmp_path: Path) -> None:
    image = {"type": "image", "path": str(tmp_path / "i.jpg"), "scale": 2, **AT}
    Image.new("RGB", (30, 20), "red").save(tmp_path / "i.jpg")
    items = [*EVERY_GRAPHIC, image]
    result = await sample.edit(GRAPHICS, layer="F.Fab", mode="append", graphics=items)
    assert result["added_count"] == len(items) == len(set(result["item_ids"]))
    assert all(c[0] == "+" for c in sample.changes)
    heads = [sample.node(i).head for i in result["item_ids"]]
    assert heads[5:8] == ["fp_text", "fp_text_box", "table"]
    assert heads[-2:] == ["zone", "image"]
    zone = sample.node(result["item_ids"][-2])
    keepout = zone.find("keepout")
    assert keepout is not None
    assert [n.get(0) for n in keepout.nodes()] == [*["not_allowed"] * 2, *["allowed"] * 3]
    # Only named texts and tables go; plain delete takes the shapes.
    text, table = result["item_ids"][5], result["item_ids"][7]
    gone = await sample.edit(GRAPHICS, layer="F.Fab", mode="delete", uuids=[text, table])
    assert gone["matched_count"] == 2
    assert (await sample.edit(GRAPHICS, layer="F.Fab", mode="delete"))["matched_count"] == 6
    error = await sample.refused(GRAPHICS, layer="F.Fab", mode="delete", uuids=[text])
    assert (error["kind"], error["field"]) == ("not_found", "uuids[0]")

    def line(x1: float, y1: float, x2: float, y2: float, width: float = 0.1) -> dict[str, Any]:
        ends = {"start": {"x": x1, "y": y1}, "end": {"x": x2, "y": y2}}
        return {"type": "line", **ends, "stroke_width": width}

    lines = [line(0, 0, 4, 0), line(4, 3, 4, 0), line(0, 3, 4, 3), line(0, 0, 0, 3)]
    extra = [line(4, 0, 0, 0), line(1, 1, 1, 1), line(0, 5, 4, 5), line(0, 0, 4, 0, 0.2)]
    await sample.edit(GRAPHICS, layer="F.Fab", mode="append", graphics=[*lines, *extra])
    done = await sample.edit(GRAPHICS, layer="F.Fab", mode="cleanup")
    assert done["cleanup"] == {
        "rectangles_created": 1,
        "duplicates_removed": 1,
        "zero_length_removed": 1,
        "merged_into_pads": 0,
    }
    assert (done["matched_count"], done["added_count"]) == (6, 1)
    rect = sample.node(done["item_ids"][0])
    end = rect.find("end")
    assert rect.head == "fp_rect"
    assert end is not None
    assert end.get(0) == "4"
    assert end.get(1) == "3"
    assert not (await sample.edit(GRAPHICS, layer="F.Fab", mode="cleanup"))["changed"]


async def test_cleanup_merges_copper_into_pads(sample: Footprint) -> None:
    await sample.edit(PAD, pad="2", hole={"width": 1, "offset": {"x": 0, "y": 0}})

    def square(x: float, y: float) -> dict[str, Any]:
        corners = {"start": {"x": x - 1, "y": y - 1}, "end": {"x": x + 1, "y": y + 1}}
        return {"type": "rect", **corners, "stroke_width": 0, "fill": "solid"}

    # Over pad 2, over the oval pad 1, over both pads 3, and over nothing.
    shapes = [square(2.5, -0.5), square(-2, 0), square(0, 4), square(20, 20)]
    await sample.edit(GRAPHICS, layer="F.Cu", mode="append", graphics=shapes)
    plain = await sample.edit(GRAPHICS, layer="F.Cu", mode="cleanup")
    assert not plain["changed"]
    done = await sample.edit(GRAPHICS, layer="F.Cu", mode="cleanup", merge_into_pads=True)
    assert done["cleanup"]["merged_into_pads"] == 1 == done["matched_count"]
    assert [w["code"] for w in done["warnings"]] == ["not_merged"] * 2
    pad = sample.node("p2")
    primitives = pad.find("primitives")
    assert pad.get(2) == "custom"
    assert primitives is not None
    pts = primitives.nodes().__next__().find("pts")
    assert pts is not None
    # The shape's centre is 1 mm to the right of a pad that is turned by 45 degrees.
    xs = [p.get_float(0) or 0 for p in pts.nodes()]
    ys = [p.get_float(1) or 0 for p in pts.nodes()]
    assert sum(xs) / 4 == pytest.approx(0.5**0.5)
    assert sum(ys) / 4 == pytest.approx(0.5**0.5)


async def test_scn_sc_inv_lib_033(sample: Footprint, sample9: Footprint) -> None:
    inner = {"layer": "In1.Cu", "mode": "append", "graphics": EVERY_GRAPHIC[:1]}
    barcodes = {"layer": "F.SilkS", "mode": "append", "graphics": BARCODES}
    area = {**EVERY_GRAPHIC[-1], "layers": ["In2.Cu"]}
    for arguments, capability in (
        (inner, "fmt_fp_inner_layers"),
        ({**inner, "layer": "F.Cu", "graphics": [area]}, "fmt_fp_inner_layers"),
        (barcodes, "fmt_barcode"),
    ):
        assert (await sample.edit(GRAPHICS, **arguments))["changed"]
        error = await sample9.refused(GRAPHICS, **arguments)
        assert (error["kind"], error["capability"], error["required_version"]) == (
            "unsupported_capability",
            capability,
            "10.0",
        )


async def test_bad_graphics(sample: Footprint, tmp_path: Path) -> None:
    (tmp_path / "i.txt").write_text("x")
    point = {"x": 1, "y": 1}
    for field, item in {
        "graphics[0]": {**EVERY_GRAPHIC[1], "mid": {"x": 1, "y": 0}},
        "graphics[0].cells": {**EVERY_GRAPHIC[7], "cells": [["a"]]},
        "graphics[0].points": {**EVERY_GRAPHIC[8], "points": [point, point]},
        "graphics[0].layers[1]": {**EVERY_GRAPHIC[-1], "layers": ["F.Cu", "x"]},
        "graphics[0].path": {"type": "image", "path": str(tmp_path / "i.txt"), **point},
    }.items():
        error = await sample.refused(GRAPHICS, layer="F.Fab", mode="append", graphics=[item])
        assert (error["kind"], error["field"]) == ("invalid_argument", field)


async def test_table_ids_by_format(sample: Footprint, sample9: Footprint) -> None:
    """KiCad 9 refuses a table with an id, so the id of its first cell names it."""
    for footprint, has_id in ((sample, True), (sample9, False)):
        arguments: dict[str, Any] = {"layer": "F.Fab", "mode": "append"}
        added = await footprint.edit(GRAPHICS, **arguments, graphics=[EVERY_GRAPHIC[7]])
        table = footprint.root.find("table")
        assert table is not None
        assert (table.find("uuid") is not None) is has_id
        assert added["item_ids"][0] in footprint.text
        gone = await footprint.edit(GRAPHICS, layer="F.Fab", mode="delete", uuids=added["item_ids"])
        assert gone["matched_count"] == 1
        assert footprint.root.find("table") is None


# Metadata


async def test_scn_sc_lib_068(sample: Footprint) -> None:
    result = await sample.edit(METADATA, tags=["resistor", "0402"])
    assert result["changed_fields"] == ["tags"]
    assert sample.changes == ['-   (tags "old tags")\n', '+   (tags "resistor 0402")\n']
    result = await sample.edit(
        METADATA, attributes=["exclude_from_bom", "smd"], tags=["resistor", "0402"]
    )
    assert result["changed_fields"] == ["attributes"]
    assert sample.changes == ["-   (attr smd)\n", "+   (attr smd exclude_from_bom)\n"]
    await sample.edit(METADATA, tags=[])
    assert sample.changes == ['-   (tags "resistor 0402")\n']
    await sample.edit(METADATA, net_tie_pad_groups=["1, 2"])
    assert sample.changes == ['+   (net_tie_pad_groups "1, 2")\n']
    for field, arguments in {
        "net_tie_pad_groups[0]": {"net_tie_pad_groups": ["1"]},
        "description": {},
        "attributes[0]": {"attributes": ["virtual"]},
        "attributes": {"attributes": ["smd", "through_hole"]},
        "tags[1]": {"tags": ["a", ""]},
        "type": {"type": "smd", "attributes": []},
    }.items():
        error = await sample.refused(METADATA, **arguments)
        assert (error["kind"], error["field"]) == ("invalid_argument", field)


async def test_metadata_blocks(sample: Footprint) -> None:
    result = await sample.edit(METADATA, description="New", attributes=[])
    assert result["changed_fields"] == ["description", "attributes"]
    assert '(descr "New")' in sample.text
    assert "(attr" not in sample.text
    await sample.edit(METADATA, type="through_hole")
    assert "(attr through_hole)" in sample.text
    sample.path.write_text(
        sample.text.replace("(attr through_hole)", "(attr smd dnp allow_soldermask_bridges)")
    )
    await sample.edit(METADATA, type="unspecified")
    assert "(attr dnp allow_soldermask_bridges)" in sample.text
    sample.path.write_text(sample.text.replace("  (future", '  (descr "again")\n  (future'))
    error = await sample.refused(METADATA, description="x")
    assert error["reason"] == "duplicate_block"


async def test_scn_sc_inv_lib_034(sample: Footprint, sample9: Footprint) -> None:
    edits: dict[str, Any] = {
        "fields": {"MPN": {"value": "RC0402"}},
        "overrides": {"clearance": 0.2, "zone_connection": "solid"},
    }
    jumpers = [["1", "2"]]
    result = await sample.edit(METADATA, **edits, jumper_pad_groups=jumpers)
    assert result["changed_fields"] == ["fields", "overrides", "jumper_pad_groups"]
    error = await sample9.refused(METADATA, **edits, jumper_pad_groups=jumpers)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_jumper_pins")
    assert (await sample9.edit(METADATA, **edits))["changed_fields"] == ["fields", "overrides"]
    for footprint in (sample, sample9):
        root = footprint.root
        assert root.value_of("clearance") == "0.2"
        assert root.value_of("zone_connect") == "2"
        field = next(p for p in root.find_all("property") if p.get(0) == "MPN")
        assert field.get(1) == "RC0402"
        assert field.value_of("hide") == "yes"
    again = await sample.edit(METADATA, **edits, jumper_pad_groups=jumpers)
    assert again["changed_fields"] == []
    assert not again["changed"]
    for layers in ({"copper_mode": "four"}, {"copper_mode": "custom", "copper_layers": 6}):
        error = await sample9.refused(METADATA, layers=layers)
        assert error["capability"] == "fmt_fp_stackup"


async def test_fields_layers_and_overrides(sample: Footprint) -> None:
    fields: dict[str, Any] = {
        "Reference": {"value": "R**", "x": 1, "hidden": True},
        "Value": {"value": "Sample", "layer": "F.SilkS"},
        "A": {"value": "1", "hidden": False, "layer": "Cmts.User"},
    }
    await sample.edit(METADATA, fields=fields)
    assert '"Reference" "R**" (at 1 -2 0) (layer "F.SilkS") (hide yes)' in sample.text
    await sample.edit(METADATA, fields={"Reference": {"value": "R**", "hidden": False}, "A": None})
    assert "hide" not in sample.text
    assert '(property "A"' not in sample.text
    for field, change in {
        "fields.Value": {"fields": {"Value": None}},
        "fields.B.layer": {"fields": {"B": {"value": "", "layer": "Top"}}},
        "layers.private_layers[0]": {"layers": {"private_layers": ["F.Cu"]}},
        "layers.user_layers[0]": {"layers": {"copper_mode": "two", "user_layers": ["F.Fab"]}},
        "layers.user_layers": {"layers": {"user_layers": ["User.1"]}},
        "layers.copper_layers": {"layers": {"copper_mode": "custom"}},
    }.items():
        error = await sample.refused(METADATA, **change)
        assert (error["kind"], error["field"]) == ("invalid_argument", field)

    def stackup() -> list[str | None]:
        block = sample.root.find("stackup")
        return [n.get(0) for n in block.nodes()] if block is not None else []

    layers = {"copper_mode": "four", "user_layers": ["User.1"], "private_layers": ["User.2"]}
    await sample.edit(METADATA, layers=layers)
    assert stackup() == ["F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "User.1"]
    assert '(private_layers "User.2")' in sample.text
    await sample.edit(METADATA, layers={"copper_mode": "two"})
    assert stackup() == ["F.Cu", "B.Cu", "User.1"]
    await sample.edit(METADATA, layers={"copper_mode": "board", "private_layers": []})
    assert not stackup()
    assert "private" not in sample.text
    await sample.edit(METADATA, duplicate_pad_numbers_are_jumpers=True)
    await sample.edit(METADATA, overrides={"solder_mask_margin": 0.1}, jumper_pad_groups=[])
    cleared = {"solder_mask_margin": None, "zone_connection": None}
    await sample.edit(METADATA, overrides=cleared, duplicate_pad_numbers_are_jumpers=False)
    assert "mask_margin" not in sample.text
    assert "are_jumpers no" in sample.text


# Models


async def test_scn_sc_lib_069(sample: Footprint, tmp_path: Path) -> None:
    pads = [line for line in sample.text.splitlines() if "(pad " in line or "(descr" in line]

    async def models(mode: str, *paths: str, **extra: Any) -> dict[str, Any]:
        items = [{"path": path, **extra} for path in paths]
        arguments = {"models": items} if items else {}
        result = await sample.edit(MODELS, mode=mode, **arguments)
        assert all(line in sample.text for line in pads)
        return result

    (tmp_path / "a.step").write_text("x")
    here = str(tmp_path / "a.step")
    one = await models("append", here)
    assert one["model_count"] == 1
    assert not one["warnings"]
    two = await models("replace", "${KIPRJMOD}/b.step", "${NOPE}/c.step")
    assert (two["matched_count"], two["added_count"], two["model_count"]) == (1, 2, 2)
    assert [w["code"] for w in two["warnings"]] == ["model_file_missing"] * 2
    up = await models("upsert", "${NOPE}/c.step", "d.step", opacity=0.5, hidden=True)
    assert (up["replaced_count"], up["added_count"], up["model_count"]) == (1, 1, 3)
    assert [m["opacity"] for m in up["models"]] == [1, 0.5, 0.5]
    assert up["models"][1]["hidden"]
    assert sample.root.children[-1].head == "model"  # type: ignore[union-attr]
    gone = await models("delete")
    assert (gone["matched_count"], gone["model_count"]) == (3, 0)
    for arguments in (
        {"mode": "append"},
        {"mode": "delete", "models": [{"path": "a"}]},
        {"mode": "append", "models": [{"path": ""}]},
        {"mode": "append", "models": [{"path": "a\0"}]},
        {"mode": "append", "models": [{"path": "a", "offset": {"x": float("inf")}}]},
        {"mode": "append", "models": [{"path": "a", "opacity": 2}]},
    ):
        assert (await sample.refused(MODELS, **arguments))["kind"] == "invalid_argument"
