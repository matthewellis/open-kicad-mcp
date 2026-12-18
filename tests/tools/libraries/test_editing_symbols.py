# SPDX-License-Identifier: Apache-2.0
"""Edits of a symbol's pins, graphics and settings, and derived symbols (SC-INV-LIB-001 to 010)."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.libraries import load_symbols
from open_kicad_mcp.kicad.sexpr import Document, Node, parse_file
from tests.fixtures.generator import write_divider_project, write_empty_project
from tests.helpers import Tools

Args = dict[str, Any]


def signal(number: str, name: str, kind: str, **more: Any) -> Args:
    return {"number": number, "name": name, "type": kind, **more}


async def make_library(tools: Tools, root: Path, major: int) -> Path:
    """R_Test, OPAMP_Test (three units), JUMPER_Test and R_Derived, in a project of that KiCad."""
    folder = write_empty_project(root / f"lib{major}", major=major).project.parent
    library = folder / "Test.kicad_sym"
    row = '(lib (name "Test") (type "KiCad") (uri "${KIPRJMOD}/Test.kicad_sym"))'
    (folder / "sym-lib-table").write_text(f"(sym_lib_table (version 7) {row})")
    resistor = [
        signal("1", "~", "passive", x=-5.08, y=0, angle=0),
        signal("2", "~", "passive", x=5.08, y=0, angle=180),
    ]
    amplifier = [signal("+", "P", "input"), signal("-", "N", "input"), signal("O", "O", "output")]
    cases: dict[str, Args] = {
        "R_Test": {"pins": resistor, "reference_prefix": "R", "footprint": "Test:R_0603_Test"},
        "OPAMP_Test": {
            "units": [
                {"pins": [{**p, "number": f"{i * 3 + n}"} for n, p in enumerate(amplifier, 1)]}
                for i in range(2)
            ],
            "power_pins": [signal("8", "V+", "power_in"), signal("4", "V-", "power_in")],
        },
        "JUMPER_Test": {"pins": [signal(str(i), f"P{i}", "passive") for i in range(1, 5)]},
    }
    for name, args in cases.items():
        await tools.ok("create_symbol", library=str(library), name=name, **args)
    await tools.ok(
        "derive_library_symbol",
        library=str(library),
        action="derive",
        symbol="R_Test",
        new_name="R_Derived",
        fields={"MPN": "X-1"},
    )
    return library


@pytest.fixture
async def lib10(tools: Tools, tmp_path: Path) -> Path:
    return await make_library(tools, tmp_path, 10)


@pytest.fixture
async def lib9(tools: Tools, tmp_path: Path) -> Path:
    return await make_library(tools, tmp_path, 9)


class Editor:
    """Calls one tool on one symbol."""

    def __init__(self, tools: Tools, name: str, library: Path, symbol: str) -> None:
        self._tools = tools
        self._name = name
        self._target = {"library": str(library), "symbol": symbol}

    async def __call__(self, action: Any = None, /, **args: Any) -> Args:
        more = {"action": action} if action else {}
        return await self._tools.ok(self._name, **{**self._target, **more, **args})

    async def fail(self, action: Any = None, /, **args: Any) -> Args:
        more = {"action": action} if action else {}
        return await self._tools.fail(self._name, **{**self._target, **more, **args})


def pins(tools: Tools, library: Path, symbol: str = "R_Test") -> Editor:
    return Editor(tools, "edit_library_symbol_pins", library, symbol)


def graphics(tools: Tools, library: Path, symbol: str = "R_Test") -> Editor:
    return Editor(tools, "edit_library_symbol_graphics", library, symbol)


def settings(tools: Tools, library: Path, symbol: str = "OPAMP_Test") -> Editor:
    return Editor(tools, "set_library_symbol_metadata", library, symbol)


def codes(body: Args) -> list[str]:
    return [w["code"] for w in body["warnings"]]


def flat(node: Node) -> str:
    """The text of a list without its layout."""
    return "".join(Document(node, suffix="").to_bytes().decode().split())


def top(library: Path, name: str) -> Node:
    return next(n for n in parse_file(library).root.find_all("symbol") if n.get(0) == name)


NC = signal("3", "NC", "no_connect", x=0, y=-5.08, angle=90)


# Pins


async def test_scn_sc_inv_lib_001(tools: Tools, lib10: Path) -> None:
    edit = pins(tools, lib10)
    added = await edit("add", pins=[NC])
    assert (added["added"], added["changed"], added["pin_count"]) == (1, True, 3)
    listed = await tools.ok("list_symbol_pins", symbol="Test:R_Test", project=str(lib10.parent))
    new = next(p for p in listed["pins"] if p["number"] == "3")
    assert (new["name"], new["type"], new["x"], new["y"], new["angle"]) == (
        *("NC", "no_connect", 0, -5.08, 90),
    )
    before = lib10.read_text()
    updated = await edit("update", pins=[{"number": "1", "name": "A"}])
    assert updated["updated"] == 1
    assert lib10.read_text().replace('(name "A"', '(name "~"', 1) in (
        before.replace('(name ""', '(name "~"', 1),
        before,
    )
    deleted = await edit("delete", pins=[{"number": "3"}])
    assert (deleted["deleted"], deleted["pin_count"]) == (1, 2)


async def test_scn_sc_inv_lib_002(tools: Tools, lib10: Path, tmp_path: Path) -> None:
    edit = pins(tools, lib10, "OPAMP_Test")
    path = tmp_path / "pins.csv"
    before = lib10.read_bytes()
    out = await edit("export_csv", csv=str(path))
    assert out["csv"] == str(path)
    assert not out["changed"]
    rows = list(csv.reader(io.StringIO(path.read_text())))
    assert ",".join(rows[0]) == (
        "Number,Name,Type,Style,Length,Orientation,X,Y,Unit,BodyStyle,Visible,NameSize,"
        "NumberSize,Alternates"
    )
    assert len(rows) == 9
    same = await edit("import_csv", csv=str(path), csv_mode="replace")
    assert not same["changed"]
    assert lib10.read_bytes() == before
    for row in rows:
        if row[0] == "2":
            row[1] = "MINUS"
        elif row[0] == "3":
            row[2] = "input"
    path.write_text("\n".join(",".join(row) for row in rows) + "\n")
    changed = await edit("import_csv", csv=str(path))
    assert (changed["updated"], changed["added"], changed["deleted"]) == (2, 0, 0)
    now = {p["number"]: p for p in changed["pins"]}
    assert (now["2"]["name"], now["3"]["type"]) == ("MINUS", "input")
    before = lib10.read_bytes()
    path.write_text("Num,Nme\n1,A\n")
    error = await edit.fail("import_csv", csv=str(path))
    assert error["kind"] == "invalid_argument"
    assert "Number, Name, Type" in error["message"]
    assert lib10.read_bytes() == before


async def test_csv_replace_and_refusals(tools: Tools, lib10: Path, tmp_path: Path) -> None:
    edit = pins(tools, lib10)
    path = tmp_path / "pins.tsv"
    path.write_text(
        "Number\tName\tType\tX\tY\tAlternates\n"
        "1\tNew\t\t\t\tA\\:B:input:line;C\\;\\\\:output:clock\n"
        "9\t~\tinput\t0\t5.08\t\n"
    )
    out = await edit("import_csv", csv=str(path), csv_mode="replace")
    assert (out["added"], out["updated"], out["deleted"]) == (1, 1, 1)
    first = out["pins"][0]
    assert first["alternates"] == [
        {"name": "A:B", "type": "input", "style": "line"},
        {"name": "C;\\", "type": "output", "style": "clock"},
    ]
    again = tmp_path / "out.csv"
    await edit("export_csv", csv=str(again))
    assert not (await edit("import_csv", csv=str(again), csv_mode="replace"))["changed"]
    before = lib10.read_bytes()
    for text, word in (
        ("Number\tType\n1\tbad\n", "bad"),
        ("Number\tX\n1\tnan\n", "nan"),
        ("Number\tX\n5\t1\n", "type"),
        ("Number\tUnit\tType\tX\tY\n5\t7\tinput\t0\t0\n", "unit"),
        ("Number\tName\n1\n", "cells"),
        ("Number\tAlternates\n1\tA:nope:line\n", "name:type:style"),
    ):
        path.write_text(text)
        error = await edit.fail("import_csv", csv=str(path))
        assert word in error["message"], text
    other = tmp_path / "other.csv"
    other.write_text("Part,Qty\nR1,2\n")
    assert (await edit.fail("export_csv", csv=str(other)))["kind"] == "conflict"
    assert other.read_text() == "Part,Qty\nR1,2\n"
    assert lib10.read_bytes() == before


async def test_scn_sc_inv_lib_003(tools: Tools, lib10: Path, lib9: Path) -> None:
    new = signal("[5-7]", "GND", "power_in", x=0, y=-5.08, angle=90)
    out = await pins(tools, lib10)("add", pins=[new])
    stacked = next(p for p in out["pins"] if p["number"] == "[5-7]")
    assert stacked["numbers"] == ["5", "6", "7"]
    before = lib9.read_bytes()
    error = await pins(tools, lib9).fail("add", pins=[new])
    assert error["kind"] == "unsupported_capability"
    assert (error["capability"], error["required_version"]) == ("fmt_stacked_pins", "10.0")
    assert lib9.read_bytes() == before
    out = await pins(tools, lib9)("add", pins=[new], stacked="explode")
    assert [p["number"] for p in out["pins"]] == ["1", "2", "5", "6", "7"]
    assert "stacked_pins_exploded" in codes(out)
    edit = pins(tools, lib10)
    out = await edit("update", pins=[{"number": "[5-7]"}], stacked="explode")
    assert out["pin_count"] == 5
    out = await edit("update", pins=[{"number": "6"}], stacked="collapse")
    assert [p["number"] for p in out["pins"]] == ["1", "2", "[5-7]"]
    assert "stacked_pins_collapsed" in codes(out)


async def test_csv_keeps_pins_that_share_a_number(
    tools: Tools, lib10: Path, tmp_path: Path
) -> None:
    edit = pins(tools, lib10)
    path = tmp_path / "pins.csv"
    twins = [{**NC, "number": "1", "name": name, "x": x} for name, x in (("Z", 0), ("B", 2.54))]
    await edit("add", pins=twins, allow_duplicate_number=True)
    await edit("export_csv", csv=str(path))
    path.write_text(path.read_text().replace("1,B,", "1,C,"))
    out = await edit("import_csv", csv=str(path), csv_mode="replace")
    assert (out["added"], out["updated"], out["deleted"]) == (0, 1, 0)


@pytest.mark.parametrize("number", ["[1-", "[]", "[3-1]", "[0-2000]", "1]", "[1,,2]"])
async def test_malformed_stacks(tools: Tools, lib10: Path, number: str) -> None:
    error = await pins(tools, lib10).fail("add", pins=[{**NC, "number": number}])
    assert error["reason"] == "malformed_stacked_number"


async def test_scn_sc_inv_lib_004(tools: Tools, lib10: Path) -> None:
    edit = pins(tools, lib10, "OPAMP_Test")
    pushed = await edit(
        "push_properties", push={"from_pin": "1", "properties": ["length"], "to": "all"}
    )
    assert pushed["updated"] == 0
    await edit("update", pins=[{"number": "1", "length": 3.81}])
    pushed = await edit(
        "push_properties", push={"from_pin": "1", "properties": ["length"], "to": "all"}
    )
    assert {p["length"] for p in pushed["pins"]} == {3.81}
    await edit("add", pins=[signal("1", "P", "input", unit=2, x=0, y=10.16)])
    synced = await edit("update", pins=[{"number": "1", "type": "passive"}], sync_units=True)
    assert [p["type"] for p in synced["pins"] if p["number"] == "1"] == ["passive"] * 2
    fixture = write_divider_project(lib10.parent.parent / "divider", major=10)
    library, sheet = fixture.symbol_library, fixture.schematic
    before = library.read_bytes()
    name = f"{library.stem}:Conn_01x03"
    out = await tools.ok(
        "edit_library_symbol_pins",
        schematic=str(sheet),
        symbol=name,
        action="update",
        pins=[{"number": "1", "new_name": "X", "new_number": "11"}],
    )
    assert out["changed"]
    assert out["schematic"] == str(sheet)
    assert out["library"] is None
    assert library.read_bytes() == before
    root = parse_file(sheet).root
    placed = next(n for n in root.find_all("symbol") if n.value_of("lib_id") == name)
    assert {p.get(0) for p in placed.find_all("pin")} == {"11", "2", "3"}
    error = await tools.fail(
        "edit_library_symbol_pins",
        schematic=str(sheet),
        symbol="Conn_01x03",
        action="delete",
        pins=[{"number": "2"}],
    )
    assert error["kind"] == "not_found"


async def test_move_renumber_and_swap(tools: Tools, lib10: Path) -> None:
    edit = pins(tools, lib10)
    moved = await edit("move", pins=[{"number": "1", "dy": 0.5}])
    assert moved["pins"][0]["y"] == 0.5
    assert codes(moved) == ["pin_off_grid"]
    await edit("move", match={"number": "1"}, pins=[{"dy": -0.5}])
    swap = [{"number": "1", "new_number": "2"}, {"number": "2", "new_number": "1"}]
    swapped = await edit("update", pins=swap)
    assert {p["number"]: p["x"] for p in swapped["pins"]} == {"1": 5.08, "2": -5.08}
    spec = {"start": 10, "step": 5, "order": "position_ccw", "prefix": "A"}
    out = await edit("renumber", renumber=spec)
    assert {p["number"]: p["x"] for p in out["pins"]} == {"A10": -5.08, "A15": 5.08}
    before = lib10.read_bytes()
    dry = await edit("delete", match={"unit": 1}, dry_run=True)
    assert (dry["deleted"], dry["pin_count"], dry["changed"]) == (2, 0, False)
    assert lib10.read_bytes() == before


async def test_pin_refusals(tools: Tools, lib10: Path) -> None:
    edit = pins(tools, lib10)
    before = lib10.read_bytes()
    cases: list[tuple[str, Args, str]] = [
        ("add", {"pins": [{**NC, "number": "1"}]}, "duplicate_pin_number"),
        ("add", {"pins": [{**NC, "type": "nope"}]}, "invalid_pin_type"),
        ("add", {"pins": [{**NC, "style": "nope"}]}, "invalid_pin_style"),
        ("add", {"pins": [{**NC, "unit": 2}]}, "out_of_range"),
        ("add", {"pins": [{**NC, "body_style": 2}]}, "out_of_range"),
        ("add", {"pins": [{"number": "3", "x": 0, "y": 0}]}, "missing"),
        ("add", {}, "missing"),
        ("update", {"pins": [{"number": "1"}]}, "empty"),
        ("update", {"pins": [{"name": "A"}]}, "missing"),
        ("move", {"pins": [{"number": "1"}]}, "missing"),
        ("delete", {"pins": [{"number": "1", "x": 1}]}, "unused"),
        ("delete", {}, "missing"),
        ("renumber", {}, "missing"),
        ("add", {"schematic": "x.kicad_sch", "pins": [NC]}, "exactly_one_of"),
    ]
    for action, args, reason in cases:
        error = await edit.fail(action, **args)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason), args
    missing = await edit.fail("update", pins=[{"number": "7", "name": "x"}])
    assert missing["kind"] == "not_found"
    derived = await pins(tools, lib10, "R_Derived").fail("add", pins=[NC])
    assert derived["reason"] == "derived_symbol"
    assert lib10.read_bytes() == before
    both = await edit("add", pins=[{**NC, "number": "1"}], allow_duplicate_number=True)
    assert "duplicate_pin_number" in codes(both)


# Graphics

RECTANGLE: Args = {"kind": "rectangle", "start": {"x": -3, "y": 2}, "end": {"x": 3, "y": -2}}
LINE: Args = {"kind": "polyline", "points": [{"x": 0, "y": 0}, {"x": 1, "y": 1}]}
CORNERS = [{"x": 0, "y": 0}, {"x": 1, "y": 1}, {"x": 2, "y": 1}, {"x": 3, "y": 0}]
STRAIGHT = {"kind": "arc", "start": CORNERS[0], "mid": CORNERS[1], "end": {"x": 2, "y": 2}}
ALL_SHAPES: list[Args] = [
    {**RECTANGLE, "radius": 0.5, "fill": "background"},
    {**LINE, "stroke": {"width": 0, "style": "dash_dot_dot", "color": "#FF000080"}},
    {"kind": "circle", "center": CORNERS[0], "radius": 1, "fill": "color", "fill_color": "#00FF00"},
    {"kind": "arc", "start": CORNERS[0], "mid": CORNERS[1], "end": CORNERS[3]},
    {"kind": "bezier", "points": CORNERS},
    {"kind": "text", "text": "T", "x": 0, "y": 3, "angle": 90, "bold": True, "justify": ["left"]},
    {"kind": "textbox", "start": CORNERS[0], "end": CORNERS[2], "text": "B", "border": False},
]


async def test_scn_sc_inv_lib_005(tools: Tools, lib10: Path) -> None:
    edit = graphics(tools, lib10)
    other = flat(top(lib10, "JUMPER_Test"))
    first = await edit("add", shapes=[RECTANGLE])
    assert (first["added"], len(first["uuids"])) == (1, 2)
    text = {"kind": "text", "text": "note", "x": 0, "y": 0}
    second = await edit("add", shapes=[text], private=True)
    assert second["uuids"][:2] == first["uuids"]
    assert '(text private "note"' in " ".join(lib10.read_text().split())
    replaced = await edit("replace", shapes=[LINE, LINE])
    assert (replaced["removed"], replaced["added"]) == (3, 2)
    assert len(set(replaced["uuids"])) == 2
    deleted = await edit("delete", uuids=[replaced["uuids"][1]])
    assert (deleted["removed"], deleted["uuids"]) == (1, replaced["uuids"][:1])
    gone = await edit.fail("delete", uuids=[first["uuids"][0]])
    assert gone["kind"] == "not_found"
    assert flat(top(lib10, "JUMPER_Test")) == other
    assert len(load_symbols(lib10).symbol("R_Test").pins()) == 2


async def test_every_shape(tools: Tools, lib10: Path, lib9: Path) -> None:
    for library in (lib10, lib9):
        out = await graphics(tools, library)("add", shapes=ALL_SHAPES)
        assert out["added"] == len(ALL_SHAPES)
        text = " ".join(library.read_text().split())
        assert "(at 0 3 900)" in text
        assert ("(radius 0.5)" in text) == (library == lib10)
        dropped = ["rounded_rectangle_dropped_kicad9"] if library == lib9 else []
        assert codes(out) == dropped


async def test_graphic_refusals(tools: Tools, lib10: Path) -> None:
    edit = graphics(tools, lib10)
    before = lib10.read_bytes()
    for action, args in (
        ("add", {"shapes": [{"kind": "bezier", "points": CORNERS[:3]}]}),
        ("add", {"shapes": [{"kind": "circle", "center": CORNERS[0], "radius": 0}]}),
        ("add", {"shapes": [STRAIGHT]}),
        ("add", {"shapes": [LINE], "unit": 5}),
        ("add", {"shapes": [LINE], "body_style": 2}),
        ("add", {"shapes": [{**RECTANGLE, "fill": "color"}]}),
        ("add", {}),
        ("delete", {"shapes": [LINE]}),
        ("move_anchor", {}),
    ):
        assert (await edit.fail(action, **args))["kind"] == "invalid_argument", args
    assert lib10.read_bytes() == before


async def test_scn_sc_inv_lib_006(tools: Tools, lib10: Path) -> None:
    old = load_symbols(lib10).symbol("R_Test")
    old_pins, old_fields, box = old.pins(), old.properties, old.body_box()
    out = await graphics(tools, lib10)("move_anchor", anchor={"dx": 2.54, "dy": 0})
    assert out["anchor_moved_by"] == {"dx": 2.54, "dy": 0}
    new = load_symbols(lib10).symbol("R_Test")
    assert [round(p.x - 2.54, 4) for p in old_pins] == [p.x for p in new.pins()]
    assert [p.y for p in old_pins] == [p.y for p in new.pins()]
    assert [round(p.x - 2.54, 4) for p in old_fields] == [round(p.x, 4) for p in new.properties]
    moved = new.body_box()
    assert box is not None
    assert moved is not None
    assert (round(box.x_min - 2.54, 4), box.y_min) == (round(moved.x_min, 4), moved.y_min)


# Settings


async def test_scn_sc_inv_lib_007(tools: Tools, lib10: Path) -> None:
    edit = settings(tools, lib10)
    wanted: Args = {
        "keywords": "op amp",
        "description": "Dual amplifier",
        "footprint_filters": ["R_*"],
        "show_pin_numbers": False,
        "units_interchangeable": False,
    }
    out = await edit(**wanted)
    assert set(out["changed_fields"]) == set(wanted)
    assert {k: out[k] for k in wanted} == wanted
    info = await tools.ok("get_symbol_info", symbol="OPAMP_Test", library=str(lib10))
    assert info["footprint_filters"] == ["R_*"]
    assert info["description"] == "Dual amplifier"
    assert info["properties"]["ki_keywords"] == "op amp"
    assert info["properties"]["ki_fp_filters"] == "R_*"
    assert "ki_locked" in info["properties"]
    again = await edit(**wanted)
    assert (again["changed"], again["changed_fields"]) == (False, [])
    back = await edit(units_interchangeable=True, show_pin_numbers=True, footprint_filters=[])
    assert len(back["changed_fields"]) == 3
    assert "ki_locked" not in lib10.read_text()


async def test_scn_sc_inv_lib_008(tools: Tools, lib10: Path) -> None:
    jumper = settings(tools, lib10, "JUMPER_Test")
    groups = [["1", "2"], ["3", "4"]]
    out = await jumper(jumper_pin_groups=groups, duplicate_pin_numbers_are_jumpers=True)
    assert out["jumper_pin_groups"] == groups
    assert out["duplicate_pin_numbers_are_jumpers"]
    amplifier = settings(tools, lib10)
    assert (await amplifier(unit_names={"1": "A"}))["unit_names"] == {"1": "A"}
    names = ["Normal", "IEC", "DeMorgan"]
    assert (await amplifier(body_style_names=names))["body_style_names"] == names
    text = flat(parse_file(lib10).root)
    assert '(jumper_pin_groups("1""2")("3""4"))' in text
    assert '(unit_name"A")' in text
    assert '(body_styles"Normal""IEC""DeMorgan")' in text
    for bad in ([["1"]], [["1", "2"], ["2", "3"]]):
        assert (await jumper.fail(jumper_pin_groups=bad))["kind"] == "invalid_argument"
    assert "jumper_pin_not_found" in codes(await jumper(jumper_pin_groups=[["1", "9"]]))
    assert (await amplifier.fail(unit_names={"9": "A"}))["reason"] == "out_of_range"
    out = await tools.ok("create_symbol", library=str(lib10), name="PWR", power="local", pins=[NC])
    assert (await settings(tools, lib10, "PWR")(keywords="x"))["power"] == "local"
    # A style in use only goes away when asked.
    await pins(tools, lib10, "OPAMP_Test")("add", pins=[{**NC, "number": "33", "body_style": 3}])
    two = {"body_style_names": ["Normal", "IEC"]}
    assert (await amplifier.fail(**two))["reason"] == "body_style_in_use"
    out = await amplifier(**two, delete_orphaned_items=True)
    assert out["body_style_names"] == ["Normal", "IEC"]
    assert '"33"' not in lib10.read_text()


async def test_scn_sc_inv_lib_009(tools: Tools, lib9: Path) -> None:
    edit = settings(tools, lib9)
    before = lib9.read_bytes()
    for args, capability in (
        ({"jumper_pin_groups": [["1", "2"]]}, "fmt_jumper_pins"),
        ({"unit_names": {"1": "A"}}, "fmt_unit_names"),
        ({"power": "local"}, "fmt_local_power"),
        ({"body_style_names": ["A", "B", "C"]}, "fmt_body_styles"),
        ({"exclusions": {"in_pos_files": False}}, "fmt_in_pos_files"),
    ):
        error = await edit.fail(**args)
        assert error["kind"] == "unsupported_capability"
        assert (error["capability"], error["required_version"]) == (capability, "10.0")
    assert lib9.read_bytes() == before
    assert (await edit(keywords="dual"))["changed"]


async def test_settings_of_every_kind(tools: Tools, lib10: Path) -> None:
    edit = settings(tools, lib10, "R_Test")
    wanted: Args = {
        "pin_name_offset": 0,
        "show_pin_names": False,
        "exclusions": {"exclude_from_sim": True, "in_bom": False, "in_pos_files": False},
        "power": "global",
    }
    out = await edit(**wanted)
    assert out["exclusions"] == {**wanted["exclusions"], "on_board": True}
    assert (out["pin_name_offset"], out["show_pin_names"], out["power"]) == (0, False, "global")
    assert not (await edit(**wanted))["changed"]
    out = await edit(show_pin_names=True, power="none")
    assert (out["pin_name_offset"], out["show_pin_names"], out["power"]) == (0, True, "none")
    assert (await edit.fail())["reason"] == "empty"
    derived = settings(tools, lib10, "R_Derived")
    out = await derived(description="Mine")
    assert (out["extends"], out["description"], out["pin_name_offset"]) == ("R_Test", "Mine", 0)
    assert (await derived.fail(power="global"))["reason"] == "derived_symbol"


# Derived symbols


async def test_scn_sc_inv_lib_010(tools: Tools, lib10: Path) -> None:
    edit = Editor(tools, "derive_library_symbol", lib10, "R_Test")
    out = await edit("derive", new_name="R_Big", fields={"Value": "10k"})
    assert (out["extends"], out["inheritance_depth"], out["new_symbol"]) == ("R_Test", 1, "R_Big")
    big = top(lib10, "R_Big")
    assert big.value_of("extends") == "R_Test"
    assert load_symbols(lib10).properties("R_Big")["Value"] == "10k"
    assert (await edit.fail("derive", new_name="R_Big"))["kind"] == "conflict"
    derived = Editor(tools, "derive_library_symbol", lib10, "R_Derived")
    assert (await derived.fail("derive", new_name="Z"))["reason"] == "base_is_derived"
    out = await derived("flatten", keep_derived=True, new_name="R_Flat")
    assert (out["extends"], out["inheritance_depth"]) == (None, 0)
    made = load_symbols(lib10)
    assert made.symbol("R_Flat").pins() == made.symbol("R_Derived").pins()
    assert made.properties("R_Flat") == {**made.properties("R_Derived"), "Value": "R_Flat"}
    assert top(lib10, "R_Flat").find("symbol") is not None


async def test_flatten_variants(tools: Tools, lib10: Path, tmp_path: Path) -> None:
    derived = Editor(tools, "derive_library_symbol", lib10, "R_Derived")
    other = tmp_path / "Other.kicad_sym"
    before = lib10.read_bytes()
    out = await derived("flatten", target_library=str(other))
    assert (out["library"], out["new_symbol"]) == (str(other), "R_Derived")
    assert lib10.read_bytes() == before
    base = Editor(tools, "derive_library_symbol", lib10, "R_Test")
    crossed = await base.fail("derive", new_name="Q", target_library=str(other))
    assert crossed["reason"] == "cross_library_derive"
    assert (await base.fail("flatten"))["reason"] == "not_derived"
    assert (await derived.fail("flatten", keep_derived=True))["reason"] == "missing"
    out = await derived("flatten", new_name="R_New")
    names = load_symbols(lib10).names
    assert "R_New" in names
    assert "R_Derived" not in names


async def test_symdir_writes_only_the_symbols_file(tools: Tools, tmp_path: Path) -> None:
    folder = write_empty_project(tmp_path / "dir", major=10).project.parent
    library = folder / "Split.kicad_symdir"
    for name in ("A", "B"):
        await tools.ok("create_symbol", library=str(library), name=name, pins=[NC])
    before = (library / "B.kicad_sym").read_bytes()
    out = await pins(tools, library, "A")("update", pins=[{"number": "3", "name": "Z"}])
    stale = out["revision"]
    assert (library / "B.kicad_sym").read_bytes() == before
    await tools.ok(
        "derive_library_symbol", library=str(library), action="derive", symbol="A", new_name="C"
    )
    assert (library / "C.kicad_sym").exists()
    error = await settings(tools, library, "A").fail(keywords="k", expected_revision=stale)
    assert error["kind"] == "conflict"
