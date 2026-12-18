# SPDX-License-Identifier: Apache-2.0
"""Creating and editing symbols."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.fixtures.generator import write_empty_project, write_symbol_library
from tests.helpers import Tools

from .conftest import World, pin, symbol

Args = dict[str, Any]


def codes(result: Args) -> list[str]:
    return [w["code"] for w in result["warnings"]]


def top(path: Path, name: str) -> Node:
    return next(s for s in parse_file(path).root.find_all("symbol") if s.get(0) == name)


def top_names(path: Path) -> list[str | None]:
    return [s.get(0) for s in parse_file(path).root.find_all("symbol")]


def unit_names(node: Node) -> list[str | None]:
    return [u.get(0) for u in node.find_all("symbol")]


def props(node: Node) -> dict[str | None, str | None]:
    return {p.get(0): p.get(1) for p in node.find_all("property")}


def signal(number: str, name: str, kind: str, **more: Any) -> Args:
    return {"number": number, "name": name, "type": kind, **more}


def on_grid(value: float) -> bool:
    return abs(value / 1.27 - round(value / 1.27)) < 1e-6


OPAMP: list[Args] = [
    signal("3", "+IN", "input"),
    signal("2", "-IN", "input"),
    signal("1", "OUT", "output"),
]


# create_symbol


async def test_scn_sc_lib_027(tools: Tools, world: World) -> None:
    library = world.symbol_library(world.project / "Lib.kicad_sym", symbol("OLD", pin("1")))
    project = {"project": str(world.project)}
    await tools.ok("register_symbol_library", library_path=str(library), **project)
    assert (await tools.ok("list_library_symbols", library="Lib", **project))["symbols"] == ["OLD"]
    await tools.ok("create_symbol", library=str(library), name="NEW1", pins=OPAMP)
    listed = await tools.ok("list_library_symbols", library="Lib", **project)
    assert listed["symbols"] == ["NEW1", "OLD"]
    assert (await tools.ok("list_symbol_pins", symbol="Lib:NEW1", **project))["pin_count"] == 3
    found = await tools.ok("search_symbols", query="NEW1", **project)
    assert found["results"][0]["lib_id"] == "Lib:NEW1"


async def test_scn_sc_lib_041(tools: Tools, tmp_path: Path) -> None:
    pins = [
        signal(f"{angle}{i}", name, kind, x=x, y=-2.54 * i, angle=angle)
        for angle, name, kind, x in (
            (0, "LONG_INPUT", "input", -5.08),
            (180, "LONG_OUTPUT", "output", 5.08),
        )
        for i in range(4)
    ]
    library = tmp_path / "new/L.kicad_sym"
    result = await tools.ok("create_symbol", library=str(library), name="X", pins=pins)
    unit = result["units"][0]
    body = unit["body"]
    needed = len("LONG_INPUT" + "LONG_OUTPUT") * 0.65 * 1.27 + 2.54 + 2 * 1.016
    assert body["max_x"] - body["min_x"] >= needed
    assert all(map(on_grid, body.values()))
    for p in unit["pins"]:
        left = p["angle"] == 0
        root = p["x"] + (p["length"] if left else -p["length"])
        assert root == pytest.approx(body["min_x" if left else "max_x"])
        assert abs(p["requested"]["x"]) == 5.08
        assert p["requested"]["y"] == p["y"]
    assert codes(result) == ["pins_displaced"]
    assert unit_names(top(library, "X")) == ["X_0_1", "X_1_1"]
    texts = {p.get(0): p.find("at") for p in top(library, "X").find_all("property")}
    reference, value = texts["Reference"], texts["Value"]
    assert reference
    assert reference.get_float(1) == pytest.approx(body["max_y"] + 2.54)
    assert value
    assert value.get_float(1) == pytest.approx(body["min_y"] - 2.54)


async def test_automatic_layout(tools: Tools, tmp_path: Path) -> None:
    pins = [
        signal("1", "VCC", "power_in"),
        signal("2", "GND", "power_in"),
        signal("3", "A", "input"),
        signal("4", "B", "bidirectional"),
        signal("5", "Y", "output"),
        signal("6", "~", "passive", angle=180),
    ]
    library = str(tmp_path / "L.kicad_sym")
    result = await tools.ok("create_symbol", library=library, name="X", pins=pins)
    placed = {p["number"]: p for p in result["units"][0]["pins"]}
    assert [placed[n]["angle"] for n in "123456"] == [270, 90, 0, 0, 180, 180]
    assert placed["3"]["y"] - placed["4"]["y"] == pytest.approx(2.54)
    assert placed["6"]["name"] == ""
    assert result["warnings"] == []
    assert all(on_grid(p["x"]) and on_grid(p["y"]) for p in placed.values())


async def test_scn_sc_lib_042(tools: Tools, tmp_path: Path) -> None:
    pins = [*OPAMP, signal("8", "V+", "power_in"), signal("4", "V-", "power_in")]
    library = tmp_path / "L.kicad_sym"
    args: Args = {"library": str(library), "name": "X", "glyph": "opamp", "pins": pins}
    result = await tools.ok("create_symbol", **args)
    assert (result["unit_count"], result["power_pin_count"]) == (2, 2)
    assert codes(result) == ["power_unit_split"]
    gate, power = result["units"]
    assert gate["glyph_used"] == "opamp"
    assert power["glyph_used"] == "rectangle"
    assert [(p["x"], p["y"]) for p in gate["pins"]] == [(-7.62, 2.54), (-7.62, -2.54), (7.62, 0)]
    assert [(p["number"], p["y"], p["angle"]) for p in power["pins"]] == [
        ("8", 7.62, 270),
        ("4", -7.62, 90),
    ]
    assert unit_names(top(library, "X")) == ["X_1_1", "X_2_1"]


@pytest.mark.parametrize(
    ("glyph", "inputs", "style"),
    [
        ("buffer", 1, "line"),
        ("schmitt_inverter", 1, "inverted"),
        ("nand", 2, "inverted"),
        ("xor", 2, "line"),
        ("nor", 2, "inverted"),
    ],
)
async def test_gates(tools: Tools, tmp_path: Path, glyph: str, inputs: int, style: str) -> None:
    pins = [signal(str(i), "", "input") for i in range(inputs)] + [signal("9", "", "output")]
    library = str(tmp_path / "L.kicad_sym")
    result = await tools.ok("create_symbol", library=library, name="X", glyph=glyph, pins=pins)
    unit = result["units"][0]
    output = unit["pins"][-1]
    assert unit["glyph_used"] == glyph
    assert result["warnings"] == []
    assert output["style"] == style
    assert output["x"] - output["length"] == pytest.approx(3.81)
    if glyph in {"xor", "nor"}:
        assert unit["pins"][0]["length"] > 3.81


async def test_scn_sc_lib_043(tools: Tools, tmp_path: Path) -> None:
    pins = [signal(str(i), f"I{i}", "input") for i in range(3)] + [signal("9", "Y", "output")]
    args: Args = {"library": str(tmp_path / "L.kicad_sym"), "pins": pins}
    result = await tools.ok("create_symbol", **args, name="X", glyph="and")
    assert result["units"][0]["glyph_used"] == "rectangle"
    assert codes(result) == ["glyph_fallback"]
    assert "2 input pins, not 3" in result["warnings"][0]["message"]
    result = await tools.ok("create_symbol", **args, name="Y", glyph="mux")
    assert codes(result) == ["unknown_glyph"]


async def test_scn_sc_lib_044(tools: Tools, tmp_path: Path) -> None:
    second = [{**p, "number": str(int(p["number"]) + 4)} for p in OPAMP]
    units = [{"pins": OPAMP, "glyph": "opamp"}, {"pins": second, "glyph": "opamp"}]
    power = [signal("4", "V+", "power_in"), signal("8", "V-", "power_in")]
    library = tmp_path / "L.kicad_sym"
    args: Args = {"library": str(library), "units": units}
    result = await tools.ok("create_symbol", **args, name="X", power_pins=power)
    assert result["unit_count"] == 3
    assert [(p["y"], p["angle"]) for p in result["units"][2]["pins"]] == [(7.62, 270), (-7.62, 90)]
    before = library.read_bytes()
    clash = [{**p, "x": 0, "y": 7.62} for p in power]
    error = await tools.fail("create_symbol", **args, name="Y", power_pins=clash)
    assert (error["kind"], error["field"]) == ("invalid_argument", "power_pins")
    assert library.read_bytes() == before


async def test_scn_sc_lib_045_and_046(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "L.kicad_sym"
    args: Args = {"library": str(library), "name": "X"}
    units = [{"pins": OPAMP}, {"pins": [signal("7", "NC", "not_connected")]}]
    error = await tools.fail("create_symbol", **args, units=units)
    assert (error["kind"], error["field"]) == ("invalid_argument", "units[1].pins[0].type")
    assert "no_connect" in error["hint"]
    line = {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 1, "y": 1}}
    placed = signal("1", "", "input", x=0, y=0)
    bad: list[tuple[Args, str]] = [
        ({"units": [{"pins": OPAMP}], "graphics": [line]}, "graphics"),
        ({}, "pins"),
        ({"pins": OPAMP, "units": [{"pins": OPAMP}]}, "pins"),
        ({"pins": OPAMP, "graphics": [line]}, "pins[0].x"),
        ({"pins": OPAMP, "power_pins": OPAMP}, "power_pins"),
        ({"pins": [placed, {**placed, "number": "2"}]}, "pins[1]"),
        ({"pins": [placed, OPAMP[0]]}, "pins[1].x"),
        ({"pins": [signal("1", "", "input", style="wavy")]}, "pins[0].style"),
        ({"pins": [signal("1", "", "input", length=0)]}, "pins[0].length"),
        ({"pins": OPAMP, "properties": {"Value": "x"}}, "properties.Value"),
        ({"pins": OPAMP, "name": "a/b"}, "name"),
        ({"pins": OPAMP, "library": str(tmp_path / "L.lib")}, "library"),
    ]
    for more, field in bad:
        error = await tools.fail("create_symbol", **{**args, **more})
        assert (error["kind"], error["field"]) == ("invalid_argument", field)
    assert not library.exists()
    pins = [signal("1", "CK", "input", style="falling_edge_clock")]
    result = await tools.ok("create_symbol", **args, pins=pins)
    assert codes(result) == ["style_alias"]
    assert result["units"][0]["pins"][0]["style"] == "edge_clock_high"


async def test_scn_sc_lib_047(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "nine.kicad_sym"
    write_symbol_library(library, 9)
    before = library.read_text()
    result = await tools.ok("create_symbol", library=str(library), name="X", pins=OPAMP)
    assert codes(result) == ["field_dropped_for_format"]
    after = library.read_text()
    assert after.startswith(before.rstrip()[:-1].rstrip())
    assert top_names(library)[-1] == "X"
    assert "in_pos_files" not in after
    assert "show_name" not in after
    cases: list[tuple[Args, str]] = [
        ({"power": "local"}, "fmt_local_power"),
        ({"body_style_names": ["A", "B"]}, "fmt_body_styles"),
    ]
    for more, capability in cases:
        error = await tools.fail("create_symbol", library=str(library), name="Y", pins=[], **more)
        assert error["capability"] == capability
        assert library.read_text() == after


async def test_scn_sc_lib_048_and_sc_inv_lib_036(tools: Tools, world: World) -> None:
    nine = write_empty_project(world.root / "nine", major=9).project.parent
    ten = write_empty_project(world.root / "ten", major=10).project.parent
    create: Args = {"name": "X", "pins": OPAMP}
    result = await tools.ok("create_symbol", library=str(world.root / "a.kicad_sym"), **create)
    assert result["format_version"] == 20251024
    assert result["warnings"] == []
    result = await tools.ok("create_symbol", library=str(nine / "libs/a.kicad_sym"), **create)
    assert result["format_version"] == 20241209
    assert codes(result) == ["kicad9_format"]
    layout: Args = {**create, "library_layout": "symdir"}
    result = await tools.ok("create_symbol", library=str(ten / "new.kicad_symdir"), **layout)
    assert result["path"].endswith("new.kicad_symdir/X.kicad_sym")
    listed = await tools.ok("list_library_symbols", library=str(ten / "new.kicad_symdir"))
    assert listed["symbols"] == ["X"]
    error = await tools.fail("create_symbol", library=str(nine / "new.kicad_symdir"), **layout)
    assert error["capability"] == "fmt_symdir"
    assert not (nine / "new.kicad_symdir").exists()
    error = await tools.fail("create_symbol", library=str(ten / "b.kicad_sym"), **layout)
    assert error["field"] == "library_layout"


async def test_scn_sc_lib_049(tools: Tools, world: World) -> None:
    old = [symbol(name, pin("1")) for name in "AXZ"]
    library = world.symbol_library(world.root / "L.kicad_sym", *old)
    before = library.read_text()
    args: Args = {"library": str(library), "name": "X", "pins": OPAMP}
    error = await tools.fail("create_symbol", **args)
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    assert library.read_text() == before
    result = await tools.ok("create_symbol", **args, overwrite=True)
    assert result["replaced"] is True
    head, tail = before.split(old[1])
    after = library.read_text()
    assert after.startswith(head)
    assert after.endswith(tail)
    assert top_names(library) == ["A", "X", "Z"]


async def test_fields_and_power_symbols(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "L.kicad_sym"
    await tools.ok(
        "create_symbol",
        library=str(library),
        name="X",
        pins=OPAMP,
        datasheet="~",
        keywords="op amp",
        footprint_filters=["SOIC*", "DIP*"],
        properties={"MPN": 'A "1"'},
        in_bom=False,
        show_pin_names=False,
    )
    node = top(library, "X")
    found = props(node)
    assert found["MPN"] == 'A "1"'
    assert found["Datasheet"] == ""
    assert found["ki_fp_filters"] == "SOIC* DIP*"
    assert found["ki_keywords"] == "op amp"
    assert node.value_of("in_bom") == "no"
    bar = {"type": "line", "start": {"x": -1, "y": -0.5}, "end": {"x": 1, "y": -0.5}}
    result = await tools.ok(
        "create_symbol",
        library=str(library),
        name="VX",
        pins=[signal("1", "", "power_in", x=0, y=0, angle=270, length=0.5)],
        graphics=[bar],
        power="local",
        body_style_names=["One", "Two"],
    )
    assert result["units"][0]["glyph_used"] == "custom"
    node = top(library, "VX")
    assert node.value_of("power") == "local"
    assert props(node)["Reference"] == "#PWR"
    assert unit_names(node) == ["VX_0_0", "VX_1_0"]


# delete_symbol and rename_symbol


async def test_scn_sc_lib_050(tools: Tools, world: World) -> None:
    items = {name: symbol(name, pin("1")) for name in "ABC"} | {"D": symbol("D", extends="B")}
    library = world.root / "L.kicad_sym"
    lines = {name: f"\t{text}\n" for name, text in items.items()}
    before = "(kicad_symbol_lib\n\t(version 20251024)\n" + "".join(lines.values()) + ")\n"
    library.write_text(before)
    error = await tools.fail("delete_symbol", library=str(library), name="B")
    assert error["kind"] == "plan_blocked"
    assert error["reasons"][0]["items"] == ["D"]
    error = await tools.fail("delete_symbol", library=str(library), name="Z")
    assert error["kind"] == "not_found"
    assert library.read_text() == before
    result = await tools.ok("delete_symbol", library=str(library), name="B", cascade=True)
    assert result["deleted"] == ["B", "D"]
    assert library.read_text() == before.replace(lines["B"], "").replace(lines["D"], "")


async def test_scn_sc_lib_052(tools: Tools, world: World) -> None:
    library = world.symbol_library(
        world.root / "L.kicad_sym",
        symbol("Base", "(text common)", pin("1")),
        symbol("Derived", extends="Base"),
    )
    before = library.read_text()
    args = {"library": str(library), "old_name": "Base"}
    error = await tools.fail("rename_symbol", **args, new_name="Derived")
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    result = await tools.ok("rename_symbol", **args, new_name="Core")
    assert (result["units_renamed"], result["extends_updated"]) == (2, 1)
    assert result["value_updated"] is True
    assert codes(result) == ["schematics_not_updated"]
    assert library.read_text() == before.replace("Base", "Core")


async def test_symdir_edits(tools: Tools, world: World) -> None:
    folder = world.project / "L.kicad_symdir"
    world.symbol_library(folder / "A.kicad_sym", symbol("A", pin("1")))
    world.symbol_library(folder / "B.kicad_sym", symbol("B", extends="A"))
    (folder / "README.md").write_text("notes")
    args = {"library": str(folder)}
    result = await tools.ok("rename_symbol", **args, old_name="A", new_name="Core")
    assert result["changed"]
    assert result["extends_updated"] == 1
    present = sorted(p.name for p in folder.iterdir())
    assert present == ["B.kicad_sym", "Core.kicad_sym", "README.md"]
    assert top(folder / "B.kicad_sym", "B").value_of("extends") == "Core"
    edited = await tools.ok(
        "set_symbol_property", **args, symbols=["Core", "B"], name="MPN", value="1"
    )
    assert props(top(folder / "Core.kicad_sym", "Core"))["MPN"] == "1"
    revision = edited["revision"]
    result = await tools.ok("delete_symbol", **args, name="B", expected_revision=revision)
    assert result["deleted"] == ["B"]
    assert not (folder / "B.kicad_sym").exists()
    error = await tools.fail("delete_symbol", **args, name="Core", expected_revision=revision)
    assert error["reason"] == "revision_mismatch"
    (folder / "~Core.kicad_sym.lck").write_text("{}")
    error = await tools.fail("delete_symbol", **args, name="Core")
    assert error["reason"] == "file_open_in_kicad"
    assert (folder / "Core.kicad_sym").exists()


async def test_stock_libraries_are_read_only(world: World) -> None:
    library = world.symbol_library(world.symbols / "S.kicad_sym", symbol("A", pin("1")))
    before = library.read_bytes()
    tools = Tools(world.project, kicad_cli="/nope", allowed_roots=(world.project,))
    error = await tools.fail("delete_symbol", library="S", name="A")
    assert error["kind"] == "path_not_allowed"
    assert library.read_bytes() == before
    result = await tools.ok(
        "copy_symbol",
        source_library="S",
        symbol="A",
        target_library="mine.kicad_sym",
        project=str(world.project),
    )
    assert result["copied"] == ["A"]
    assert (world.project / "mine.kicad_sym").exists()


# copy_symbol and export_symbol


async def test_scn_sc_lib_053(tools: Tools, world: World) -> None:
    source = world.symbol_library(
        world.root / "S.kicad_sym",
        symbol("X", "(text t)", pin("1")),
        symbol("B", pin("1"), pin("2")),
        symbol("D", extends="B", MPN="d"),
    )
    target = world.root / "T.kicad_sym"
    args: Args = {"source_library": str(source), "target_library": str(target)}
    result = await tools.ok("copy_symbol", **args, symbol="X", new_name="X2")
    assert result["created_library"] is True
    assert result["copied"] == ["X2"]
    node = top(target, "X2")
    assert unit_names(node) == ["X2_0_1", "X2_1_1"]
    assert props(node)["Value"] == "X2"
    error = await tools.fail("copy_symbol", **args, symbol="X", new_name="X2")
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    error = await tools.fail("copy_symbol", **args, symbol="D", include_parents="none")
    assert error["kind"] == "plan_blocked"
    result = await tools.ok("copy_symbol", **args, symbol="D")
    assert result["copied"] == ["B", "D"]
    flat_args: Args = {**args, "symbol": "D", "new_name": "F", "include_parents": "flatten"}
    assert (await tools.ok("copy_symbol", **flat_args))["copied"] == ["F"]
    flat = top(target, "F")
    assert flat.find("extends") is None
    assert unit_names(flat) == ["F_0_1", "F_1_1"]
    assert props(flat)["MPN"] == "d"
    assert props(flat)["Value"] == "F"
    error = await tools.fail("copy_symbol", **args, symbol="D", new_name="B", overwrite=True)
    assert error["reasons"][0]["code"] == "derived_cycle"


async def test_copy_between_formats(tools: Tools, world: World) -> None:
    nine, ten = world.root / "nine.kicad_sym", world.root / "ten.kicad_sym"
    write_symbol_library(nine, 9)
    nine.write_text(nine.read_text().replace('(name ""', '(name "~"'))
    await tools.ok("copy_symbol", source_library=str(nine), symbol="R", target_library=str(ten))
    assert '"~"' not in ten.read_text()  # KiCad 10 would show it as a name
    back: Args = {"source_library": str(ten), "target_library": str(nine), "new_name": "R2"}
    error = await tools.fail("copy_symbol", **back, symbol="R")
    assert error["reason"] == "source_newer_than_target"


async def test_scn_sc_lib_054(tools: Tools, world: World) -> None:
    source = world.symbol_library(
        world.root / "S.kicad_sym", symbol("B", pin("1")), symbol("D", extends="B")
    )
    output = world.root / "out.kicad_sym"
    args: Args = {"library": str(source), "output": str(output)}
    result = await tools.ok("export_symbol", **args, symbol="D")
    assert result["flattened"] is True
    assert result["format_version"] == 20251024
    assert top_names(output) == ["D"]
    assert top(output, "D").find("extends") is None
    before = output.read_bytes()
    error = await tools.fail("export_symbol", **args, symbol="B")
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    assert output.read_bytes() == before
    args["overwrite"] = True
    assert (await tools.ok("export_symbol", **args, symbol="B"))["changed"]
    result = await tools.ok("export_symbol", **args, symbol="D", flatten_derived=False)
    assert codes(result) == ["extends_unresolved"]


# set_symbol_property

PROPERTY_LIBRARY = """(kicad_symbol_lib
  (version 20241209)
  (symbol "X"
    (property "Reference" "U" (at 0 0 0))
    (property "MPN" "old"
      (at 1 2 90)
      (effects (font (size 0.8 0.8)) (justify left) (hide yes))
    )
    (symbol "X_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "A") (number "1"))
    )
  )
)
"""


async def test_scn_sc_lib_051(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "L.kicad_sym"
    library.write_text(PROPERTY_LIBRARY)
    args: Args = {"library": str(library), "symbol": "X"}
    result = await tools.ok("set_symbol_property", **args, name="MPN", value="new")
    assert (result["action"], result["value"], result["hidden"]) == ("updated", "new", True)
    changed = PROPERTY_LIBRARY.replace('"old"', '"new"')
    assert library.read_text() == changed
    result = await tools.ok("set_symbol_property", **args, name="MPN", value="new")
    assert (result["action"], result["changed"]) == ("unchanged", False)

    result = await tools.ok("set_symbol_property", **args, name="LCSC", value="C1")
    assert (result["action"], result["hidden"]) == ("added", True)
    heads = [(n.head, n.get(0)) for n in top(library, "X").nodes()]
    assert heads[-2:] == [("property", "LCSC"), ("symbol", "X_1_1")]
    text = library.read_text()
    assert '\n    (property "LCSC" "C1"\n' in text
    assert "show_name" not in text
    await tools.ok("set_symbol_property", **args, name="LCSC", remove=True)
    assert library.read_text() == changed

    await tools.ok("set_symbol_property", **args, name="MPN", value="new", x=3, hidden=False)
    expected = changed.replace("(at 1 2 90)", "(at 3 2 0)").replace(" (hide yes)", "")
    assert library.read_text() == expected
    bad: list[tuple[Args, str]] = [
        ({"name": "Value", "remove": True}, "invalid_argument"),
        ({"name": "MPN"}, "invalid_argument"),
        ({"name": "Nope", "remove": True}, "not_found"),
        ({"name": "MPN", "value": "1", "symbol": "X_1_1"}, "invalid_argument"),
        ({"name": "MPN", "value": "1", "symbol": "Y"}, "not_found"),
    ]
    for more, kind in bad:
        assert (await tools.fail("set_symbol_property", **{**args, **more}))["kind"] == kind


@pytest.mark.parametrize("version", [20241209, 20251024])
@pytest.mark.parametrize(
    "marker", ["(effects (font (size 1 1)) hide)", "(hide yes) (effects (hide yes))", "hide"]
)
async def test_hide_markers(tools: Tools, tmp_path: Path, version: int, marker: str) -> None:
    library = tmp_path / "L.kicad_sym"
    item = f'(property "P" "1" (at 0 0 0) {marker})'
    library.write_text(f'(kicad_symbol_lib (version {version})\n (symbol "X" {item}))\n')
    args: Args = {"library": str(library), "symbol": "X", "name": "P", "value": "2"}
    assert (await tools.ok("set_symbol_property", **args))["hidden"] is True
    (node,) = top(library, "X").find_all("property")
    effects = node.find("effects")
    assert effects is not None
    assert (node.find("hide") is not None) is (version == 20251024)
    assert (effects.find("hide") is not None) is (version == 20241209)
    assert library.read_text().count("hide") == 1
    result = await tools.ok("set_symbol_property", **args, hidden=False)
    assert result["hidden"] is False
    assert "hide" not in library.read_text()


async def test_scn_sc_inv_lib_035(tools: Tools, world: World) -> None:
    library = world.symbol_library(
        world.root / "L.kicad_sym",
        symbol("A", pin("1"), Manufacturer="Acme"),
        symbol("B", pin("1")),
        symbol("D", extends="B"),
    )
    args: Args = {
        "library": str(library),
        "symbols": "*",
        "name": "Manufacturer",
        "value": "Zeta",
        "only_if_missing": True,
    }
    result = await tools.ok("set_symbol_property", **args)
    assert result["results"] == [
        {"symbol": "A", "action": "unchanged"},
        {"symbol": "B", "action": "added"},
    ]
    assert props(top(library, "A"))["Manufacturer"] == "Acme"
    assert (await tools.ok("set_symbol_property", **args))["changed"] is False
    result = await tools.ok("set_symbol_property", **args, include_derived=True)
    assert [r["symbol"] for r in result["results"]] == ["A", "B", "D"]


# set_symbol_pin_type


def loose(number: str) -> str:
    return pin(number, f"N{number}", kind="unspecified")


async def test_scn_sc_lib_030_to_034(tools: Tools, world: World) -> None:
    with_alternate = loose("1")[:-1] + ' (alternate "ALT" unspecified line))'
    first = symbol("A", with_alternate, loose("2"), Description="unspecified")
    library = world.symbol_library(
        world.root / "L.kicad_sym", first, symbol("B", loose("1")), symbol("D", extends="A")
    )
    before = library.read_text()
    args: Args = {
        "library": str(library),
        "type": "passive",
        "symbols": ["A"],
        "from_type": "unspecified",
    }
    plan = await tools.ok("set_symbol_pin_type", **args)
    assert (plan["dry_run"], plan["change_count"], plan["changed"]) == (True, 2, False)
    assert library.read_text() == before
    error = await tools.fail("set_symbol_pin_type", **args, dry_run=False)
    assert (error["kind"], error["field"]) == ("invalid_argument", "expected_plan_revision")
    apply: Args = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    error = await tools.fail("set_symbol_pin_type", **{**args, "type": "input"}, **apply)
    assert error["kind"] == "stale_target"
    assert library.read_text() == before
    result = await tools.ok("set_symbol_pin_type", **args, **apply)
    assert result["changed"]
    assert result["symbols_changed"] == ["A"]
    expected = first.replace("(pin unspecified", "(pin passive")
    assert library.read_text() == before.replace(first, expected)

    again = await tools.ok("set_symbol_pin_type", **args)
    assert (again["change_count"], again["already_correct"]) == (0, 2)
    result = await tools.ok("set_symbol_pin_type", **{**args, "symbols": ["D"]})
    assert result["symbols_without_own_pins"] == [{"symbol": "D", "parent": "A"}]
    result = await tools.ok("set_symbol_pin_type", **args, pin_numbers=["1", "77"])
    assert result["missing_pin_numbers"] == ["77"]
    result = await tools.ok("set_symbol_pin_type", **{**args, "symbols": ["Q"]})
    assert result["missing_symbols"] == ["Q"]
    assert "not in the library" in result["message"]
    error = await tools.fail("set_symbol_pin_type", **{**args, "type": "powerin"})
    assert error["kind"] == "invalid_argument"
    assert "power_in" in error["valid_types"]
    error = await tools.fail("set_symbol_pin_type", **{**args, "symbols": ["A_0_1"]})
    assert error["reason"] == "unit_name"


async def test_scn_sc_lib_033_truncation(tools: Tools, world: World) -> None:
    pins = "".join(loose(str(i)) for i in range(500))
    library = world.symbol_library(world.root / "L.kicad_sym", symbol("A", pins))
    result = await tools.ok("set_symbol_pin_type", library=str(library), style="clock")
    assert (result["change_count"], len(result["changes"])) == (500, 200)
    assert result["changes_truncated"] is True


async def test_scn_sc_lib_035(tools: Tools, world: World) -> None:
    folder = world.root / "L.kicad_symdir"
    for name, kind in (("A", "input"), ("B", "unspecified"), ("C", "input")):
        world.symbol_library(folder / f"{name}.kicad_sym", symbol(name, pin("1", kind=kind)))

    def state() -> dict[str, tuple[bytes, int]]:
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}

    before = state()
    args: Args = {"library": str(folder), "type": "input"}
    plan = await tools.ok("set_symbol_pin_type", **args)
    apply: Args = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    await tools.ok("set_symbol_pin_type", **args, **apply)
    after = state()
    assert [n for n in sorted(before) if before[n] != after[n]] == ["B.kicad_sym"]


# repair_flat_symbols

FLAT = """(symbol "{0}"
    (property "Value" "F" (at 0 0 0))
    (pin input line (at 0 0 0) (length 2.54) (name "A") (number "1"))
    (property "Datasheet" "d" (at 0 0 0))
    (rectangle (start 0 0) (end 1 1) (stroke (width 0) (type default)) (fill (type none)))
  )"""


async def test_scn_sc_lib_039(tools: Tools, world: World) -> None:
    good = symbol("G", pin("1"))
    library = world.symbol_library(world.root / "L.kicad_sym", good, FLAT.format("F"))
    # Vendor files are often old, and only whole lists move.
    library.write_text(library.read_text().replace("20251024", "20211014"))
    before = library.read_bytes()
    plan = await tools.ok("repair_flat_symbols", path=str(library))
    assert plan["flat_symbols"] == ["F"]
    assert plan["repaired"] == []
    assert plan["skipped"] == [{"name": "G", "reason": "has_units"}]
    assert library.read_bytes() == before
    apply: Args = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    result = await tools.ok("repair_flat_symbols", path=str(library), **apply)
    assert result["repaired"] == ["F"]
    assert good in library.read_text()
    node = top(library, "F")
    assert [n.head for n in node.nodes()] == ["property", "property", "symbol"]
    (unit,) = node.find_all("symbol")
    assert unit.get(0) == "F_1_1"
    assert [n.head for n in unit.nodes()] == ["pin", "rectangle"]
    assert (await tools.ok("repair_flat_symbols", path=str(library)))["flat_symbols"] == []


async def test_scn_sc_lib_040(tools: Tools, world: World) -> None:
    sheet = write_empty_project(world.root / "s").schematic
    text = sheet.read_text()
    assert (await tools.ok("repair_flat_symbols", path=str(sheet)))["flat_symbols"] == []
    end = text.index(")", text.index("(lib_symbols"))
    sheet.write_text(text[:end] + "\n" + FLAT.format("Lib:Part") + text[end:])
    lock = sheet.with_name(f"~{sheet.name}.lck")
    lock.write_text("{}")
    plan = await tools.ok("repair_flat_symbols", path=str(sheet))
    assert plan["flat_symbols"] == ["Lib:Part"]
    apply: Args = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    error = await tools.fail("repair_flat_symbols", path=str(sheet), **apply)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    lock.unlink()
    await tools.ok("repair_flat_symbols", path=str(sheet), **apply)
    assert '(symbol "Part_1_1"' in sheet.read_text()


async def test_old_libraries_are_not_rewritten(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "L.kicad_sym"
    library.write_text(PROPERTY_LIBRARY.replace("20241209", "20211014"))
    error = await tools.fail("delete_symbol", library=str(library), name="X")
    assert error["kind"] == "unsupported_capability"
    plan = await tools.ok("set_symbol_pin_type", library=str(library), type="output")
    assert plan["change_count"] == 1
