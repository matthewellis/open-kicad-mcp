# SPDX-License-Identifier: Apache-2.0
"""Symbol search, listing, description, pins and duplicates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .conftest import World, pin, symbol

TWO_PINS = f"{pin('1', y=3.81)} {pin('2', y=-3.81)}"
BODY = "(rectangle (start -1 -2) (end 1 2) (stroke (width 0.25) (type default)))"


def stock(world: World, libraries: dict[str, list[str]]) -> None:
    """Stock libraries, registered in this order."""
    for name, symbols in libraries.items():
        world.symbol_library(world.symbols / f"{name}.kicad_sym", *symbols)
    world.table(
        world.config / "sym-lib-table",
        [(n, f"${{KICAD10_SYMBOL_DIR}}/{n}.kicad_sym") for n in libraries],
    )


def ids(result: dict[str, Any]) -> list[str]:
    return [r["lib_id"] for r in result["results"]]


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


async def test_scn_sc_lib_023(tools: Tools, world: World) -> None:
    others = {f"Other{i}": [symbol(f"ESP32_DEVKIT{i}")] for i in range(3)}
    target = [
        symbol("ESP32-WROOM", LCSC="C82899"),
        symbol("ESP32", Manufacturer_Part_Number="ABC-1"),
        symbol("MOD1", Description="A module with an ESP32 inside"),
    ]
    stock(world, {**others, "Target": target})
    result = await tools.ok("search_symbols", query="c82899")
    assert ids(result) == ["Target:ESP32-WROOM"]
    assert (result["results"][0]["score"], result["results"][0]["matched_fields"]) == (
        1000,
        ["lcsc"],
    )
    result = await tools.ok("search_symbols", query=" esp32 ")
    assert ids(result)[0] == "Target:ESP32"
    assert ids(result)[-1] == "Target:MOD1"
    assert result["results"][0]["score"] == 500 + 400 + 100 + 80
    assert "Target:MOD1" not in ids(await tools.ok("search_symbols", query="esp32", fields="name"))
    result = await tools.ok("search_symbols", query="abc-1", library="targ")
    assert result["results"][0]["mpn"] == "ABC-1"
    result = await tools.ok("search_symbols", query="esp32", limit=2)
    assert (result["count"], result["total_matches"], result["truncated"]) == (2, 6, True)
    for bad in ({"query": " "}, {"query": "x", "limit": 501}):
        assert (await tools.fail("search_symbols", **bad))["kind"] == "invalid_argument"


async def test_scn_sc_lib_024(tools: Tools, world: World) -> None:
    folder = world.project / "lib.kicad_symdir"
    world.symbol_library(folder / "MYSYM.kicad_sym", symbol("MYSYM", BODY, TWO_PINS))
    world.symbol_library(folder / "KID.kicad_sym", symbol("KID", extends="MYSYM"))
    world.table(world.project / "sym-lib-table", [("lib", "${KIPRJMOD}/lib.kicad_symdir")])
    project = str(world.project)
    assert ids(await tools.ok("search_symbols", query="MYSYM", project=project)) == ["lib:MYSYM"]
    assert ids(await tools.ok("search_symbols", query="MYSYM")) == []
    listed = await tools.ok("list_library_symbols", library="lib", project=project)
    assert (listed["layout"], listed["symbols"]) == ("directory", ["KID", "MYSYM"])
    info = await tools.ok("get_symbol_info", symbol="lib:KID", project=project)
    assert info["pin_count"] == 2
    assert info["path"].endswith("/KID.kicad_sym")


async def test_search_skips_what_it_cannot_read(tools: Tools, world: World) -> None:
    stock(world, {"Good": [symbol("A1")], "Bad": []})
    (world.symbols / "Bad.kicad_sym").write_text("(kicad_symbol_lib (symbol ")
    table = world.config / "sym-lib-table"
    rows = [("Good", str(world.symbols / "Good.kicad_sym")), ("Bad", "/nope.kicad_sym")]
    external = [("Web", "https://example.test", "HTTP"), ("Old", str(table), "Legacy")]
    world.table(table, [*rows, *external])
    result = await tools.ok("search_symbols", query="a1")
    assert ids(result) == ["Good:A1"]
    assert codes(result) == ["library_skipped"] * 2
    result = await tools.ok("search_symbols", query="a1", include_external=True)
    assert sorted(codes(result)) == ["library_skipped", "library_skipped", "provider_disabled"]


async def test_scn_sc_lib_025(tools: Tools, world: World) -> None:
    units = (BODY, TWO_PINS, pin("3"))
    stock(
        world,
        {
            "Lib": [
                symbol("C", *units, Value='(odd) \\"text\\"', MPN="N/A"),
                symbol("A", *units),
                symbol("_HIDDEN"),
                symbol("B"),
                symbol("D", extends="A", Description="derived"),
            ]
        },
    )
    result = await tools.ok("list_library_symbols", library="Lib", limit=2)
    assert (result["total"], result["truncated"], result["format_version"]) == (5, True, 20251024)
    result = await tools.ok("list_library_symbols", library=str(world.symbols / "Lib.kicad_sym"))
    assert result["symbols"] == ["_HIDDEN", "A", "B", "C", "D"]
    assert result["library"] == "Lib"
    result = await tools.ok(
        "list_library_symbols", library="Lib", include_metadata=True, filter="d"
    )
    hidden, derived = result["symbols"]
    assert hidden["pin_count"] == 0
    assert (derived["extends"], derived["pin_count"], derived["unit_count"]) == ("A", 3, 2)
    result = await tools.ok(
        "list_library_symbols", library="Lib", include_metadata=True, filter="C"
    )
    assert (result["symbols"][0]["value"], result["symbols"][0]["mpn"]) == ('(odd) "text"', "")
    error = await tools.fail("list_library_symbols", library="M")
    assert (error["kind"], error["available_count"]) == ("not_found", 1)
    assert error["hint"]
    broken = world.project / "broken.kicad_sym"
    for text in ("(kicad_symbol_lib\n (symbol", "(kicad_sch)", "", "(kicad_symbol_lib) x"):
        broken.write_text(text)
        error = await tools.fail("list_library_symbols", library=str(broken))
        assert error["kind"] == "invalid_argument", text
    broken.write_text("(kicad_symbol_lib\n (symbol")
    assert (await tools.fail("list_library_symbols", library=str(broken)))["line"] == 2


async def test_scn_sc_lib_026(tools: Tools, world: World) -> None:
    base = symbol("Base", BODY, TWO_PINS, ki_fp_filters="R_* C_*", ki_keywords="res")
    base = base.replace('"ki fp filters"', '"ki_fp_filters"').replace("ki keywords", "ki_keywords")
    stock(
        world,
        {
            "One": [base, symbol("Child", extends="Base", Value="10k"), symbol("R", TWO_PINS)],
            "Two": [symbol("R"), symbol("Orphan", extends="Gone"), symbol("Loop", extends="Loop")],
        },
    )
    info = await tools.ok("get_symbol_info", symbol="One:Child")
    assert (info["pin_count"], info["value"], info["extends_chain"]) == (2, "10k", ["Base"])
    assert info["footprint_filters"] == ["R_*", "C_*"]
    assert info["keywords"] == "res"
    info = await tools.ok("get_symbol_info", symbol="R", include_pins=False)
    assert (info["lib_id"], info["also_found_in"], info["pins"]) == ("One:R", ["Two"], None)
    for name in ("Orphan", "Loop"):
        info = await tools.ok("get_symbol_info", symbol=f"Two:{name}")
        assert codes(info) == ["extends_unresolved"]
        assert info["extends_chain"] == []
    error = await tools.fail("get_symbol_info", symbol="One:Chid")
    assert (error["kind"], error["suggestions"]) == ("not_found", ["Child"])
    for bad in ({"symbol": "a/b"}, {"symbol": ":x"}, {"symbol": "One:R", "library": "Two"}):
        assert (await tools.fail("get_symbol_info", **bad))["kind"] == "invalid_argument"
    loose = world.symbol_library(world.project / "Loose.kicad_sym", symbol("Z", TWO_PINS))
    info = await tools.ok("get_symbol_info", symbol="Z", library=str(loose))
    assert (info["lib_id"], info["library"], info["pin_count"]) == (None, None, 2)


async def test_symbol_attributes(tools: Tools, world: World) -> None:
    text = (
        '(symbol "P" (power global) (body_styles demorgan) (in_bom no) (on_board yes)'
        ' (property private "Reference" "#PWR" (at 1 2 90) (effects (font) hide))'
        ' (symbol "P_1_1" (pin power_in inverted (at 0 0 90) (length 1) hide (name "V"'
        ' (effects (font (size 1 1)))) (number "1") (alternate "ALT" output clock)))'
        ' (symbol "P_1_2" (arc (start 1 0) (mid 0 -1) (end -1 0))))'
    )
    stock(world, {"Lib": [text]})
    info = await tools.ok("get_symbol_info", symbol="Lib:P")
    assert (info["power"], info["in_bom"], info["on_board"]) == (True, False, True)
    assert (info["reference_prefix"], info["body_styles"]) == ("#PWR", 2)
    detail = info["property_details"][0]
    assert (detail["x"], detail["y"], detail["angle"], detail["hidden"]) == (1, 2, 90, True)
    found = info["pins"][0]
    assert (found["style"], found["hidden"], found["name"]) == ("inverted", True, "V")
    assert found["alternates"] == [{"name": "ALT", "type": "output", "style": "clock"}]
    pins = await tools.ok("list_symbol_pins", symbol="Lib:P")
    box = pins["body_bbox"]
    assert (box["y_min"], box["y_max"], box["width"]) == (-1, 0, 2)


async def test_scn_sc_lib_027_freshness(tools: Tools, world: World) -> None:
    """Rewriting the file stands in for create_symbol, a later milestone."""
    stock(world, {"Lib": [symbol("OLD1")]})
    assert ids(await tools.ok("search_symbols", query="1")) == ["Lib:OLD1"]
    stock(world, {"Lib": [symbol("OLD1"), symbol("NEW1", TWO_PINS)]})
    assert ids(await tools.ok("search_symbols", query="new1")) == ["Lib:NEW1"]
    assert (await tools.ok("list_library_symbols", library="Lib"))["total"] == 2
    assert (await tools.ok("list_symbol_pins", symbol="Lib:NEW1"))["pin_count"] == 2


async def test_scn_sc_lib_028(tools: Tools, world: World) -> None:
    def scrambled(numbers: list[str]) -> str:
        return " ".join(pin(n) for n in sorted(numbers))

    twelve = [str(i) for i in range(1, 13)]
    balls = [*(f"A{i}" for i in range(1, 11)), "B1"]
    stock(
        world,
        {
            "Lib": [
                symbol("Twelve", scrambled(twelve)),
                symbol("Bga", scrambled(balls)),
                symbol("Three", pin("1"), pin("3") + pin("2")),
                symbol("Kid", extends="Three"),
            ]
        },
    )
    for name, expected in (("Twelve", twelve), ("Bga", balls), ("Kid", ["1", "2", "3"])):
        result = await tools.ok("list_symbol_pins", symbol=f"Lib:{name}")
        assert [p["number"] for p in result["pins"]] == expected
    assert [p["unit"] for p in result["pins"]] == [0, 1, 1]
    error = await tools.fail("list_symbol_pins", symbol="R")
    assert (error["kind"], error["field"]) == ("invalid_argument", "symbol")
    error = await tools.fail("list_symbol_pins", symbol="Lib:Hree")
    assert (error["kind"], error["suggestions"]) == ("not_found", ["Three"])
    for bad in ({}, {"symbol": "Lib:Kid", "symbols": ["Lib:Kid"]}, {"symbols": []}):
        assert (await tools.fail("list_symbol_pins", **bad))["kind"] == "invalid_argument"


async def test_scn_sc_lib_029(tools: Tools, world: World) -> None:
    led = pin("1", "K", x=-3.81) + pin("2", "A", x=3.81)
    amp = pin("1", kind="output") + pin("2", kind="input")
    stock(world, {"Device": [symbol("R", BODY, TWO_PINS), symbol("LED", led), symbol("AMP", amp)]})
    wanted = ["Device:R", "Device:LED", "Device:AMP"]
    result = await tools.ok("list_symbol_pins", symbols=wanted, compact=True)
    assert result["outcome"] == "complete"
    r, diode, opamp = (result["results"][name] for name in wanted)
    assert r["pins"][0] == {"number": "1", "name": "", "type": "passive"}
    assert (r["pin_envelope"]["width"], r["pin_envelope"]["height"]) == (2.54, 10.16)
    assert r["body_bbox"]["height"] == 4
    assert [p["name"] for p in diode["pins"]] == ["K", "A"]
    assert "x" in opamp["pins"][0]
    assert opamp["body_bbox"] is None
    result = await tools.ok("list_symbol_pins", symbols=[*wanted, "Bogus:X"])
    assert result["outcome"] == "partial"
    assert len(result["results"]) == 4
    assert result["results"]["Bogus:X"]["error"]["kind"] == "not_found"
    error = await tools.fail("list_symbol_pins", symbols=["Bogus:X", "R"])
    assert error["kind"] == "not_found"
    assert error["errors"]["R"]["kind"] == "invalid_argument"


# Duplicates


async def test_scn_sc_lib_036(tools: Tools, world: World) -> None:
    stock(
        world,
        {
            "Lib": [
                symbol("P1", TWO_PINS, MPN="ABC123"),
                symbol("P2", TWO_PINS, Manufacturer_Part_Number="abc123", Datasheet="x.pdf"),
                *(symbol(f"N{i}", TWO_PINS, MPN="N/A") for i in range(6)),
            ],
            "Empty": [],
        },
    )
    result = await tools.ok("find_duplicate_symbols", library="Lib")
    assert (result["group_count"], result["duplicate_symbol_count"]) == (1, 1)
    group = result["groups"][0]
    assert group["evidence"] == [{"strategy": "mpn", "key": "ABC123", "members": ["P1", "P2"]}]
    assert (group["suggested_keep"], group["keep_reason"]) == ("P2", "none_used_most_complete")
    assert group["members"][1]["mpn_property"] == "Manufacturer Part Number"
    result = await tools.ok("find_duplicate_symbols", library="Lib", ignore_case=False)
    assert result["group_count"] == 0
    result = await tools.ok("find_duplicate_symbols", library="Lib", min_group_size=3)
    assert result["group_count"] == 0
    result = await tools.ok("find_duplicate_symbols", library="Empty")
    assert (result["symbol_count"], result["groups"]) == (0, [])
    error = await tools.fail("find_duplicate_symbols", library="Lib", match_by=["bogus"])
    assert error["kind"] == "invalid_argument"


async def test_scn_sc_lib_037(tools: Tools, world: World, tmp_path: Path) -> None:
    library = world.symbol_library(
        world.project / "MyLib.kicad_sym",
        symbol("R", TWO_PINS, MPN="X1"),
        symbol("U1", TWO_PINS, MPN="X1"),
    )

    def placed(lib_id: str, times: int) -> str:
        return f'(symbol (lib_id "{lib_id}") (at 0 0 0))' * times

    sheet = '(sheet (property "Sheetname" "c") (property "Sheetfile" "ch.kicad_sch"))'
    root = world.project / "p.kicad_sch"
    root.write_text(f"(kicad_sch {placed('MyLib:R', 2)} {placed('Device:R', 50)} {sheet * 4})")
    (world.project / "ch.kicad_sch").write_text(f"(kicad_sch {placed('MyLib:U1', 1)})")
    backups = world.project / "p-backups"
    backups.mkdir()
    (backups / "old.kicad_sch").write_text(f"(kicad_sch {placed('MyLib:U1', 99)})")
    result = await tools.ok(
        "find_duplicate_symbols",
        library=str(library),
        schematics=[str(world.project), "/typo"],
    )
    members = {m["name"]: m["usage_count"] for m in result["groups"][0]["members"]}
    assert members == {"R": 2, "U1": 4}
    assert result["sheet_instances"] == {"ch.kicad_sch": 4}
    assert result["missing_paths"] == ["/typo"]
    assert result["nicknames_seen"] == ["Device", "MyLib"]
    assert codes(result) == ["missing_paths", "nickname_mismatch"]
    assert "do not retire" in result["warnings"][0]["message"]
    group = result["groups"][0]
    assert (group["suggested_keep"], group["keep_reason"]) == ("U1", "most_used")

    # A nickname from the table beside the sheet, and a child sheet that was not given.
    world.table(world.project / "sym-lib-table", [("Device", "${KIPRJMOD}/MyLib.kicad_sym")])
    result = await tools.ok("find_duplicate_symbols", library=str(library), schematics=[str(root)])
    assert result["library_nicknames"] == ["MyLib", "Device"]
    assert codes(result) == ["sheets_not_scanned"]
    group = result["groups"][0]
    assert (group["suggested_keep"], group["keep_reason"]) == ("R", "only_one_in_use")
    assert group["unused_members"] == ["U1"]
    assert group["members"][0]["usage_count"] == 52


async def test_scn_sc_lib_038(tools: Tools, world: World) -> None:
    stock(
        world,
        {
            "Lib": [
                symbol("R_1k", BODY, TWO_PINS, Footprint="F:R"),
                symbol("R_2k", BODY.replace(" (end", "\n   (end"), TWO_PINS, Footprint="F:R"),
                symbol("Other", BODY, pin("1")),
            ]
        },
    )
    assert (await tools.ok("find_duplicate_symbols", library="Lib"))["group_count"] == 0
    result = await tools.ok("find_duplicate_symbols", library="Lib", match_by=["graphics"])
    assert [m["name"] for m in result["groups"][0]["members"]] == ["R_1k", "R_2k"]


@pytest.mark.parametrize("cyclic", [True, False])
async def test_sheet_cycles_end(tools: Tools, world: World, cyclic: bool) -> None:
    stock(world, {"Lib": [symbol("A", MPN="1"), symbol("B", MPN="1")]})

    def sheet(target: str) -> str:
        return f'(sheet (property "Sheetfile" "{target}"))'

    text = '(kicad_sch (symbol (lib_id "Lib:A")) '
    (world.project / "a.kicad_sch").write_text(text + sheet("b.kicad_sch") + ")")
    back = sheet("a.kicad_sch") if cyclic else ""
    (world.project / "b.kicad_sch").write_text(text + back + ")")
    result = await tools.ok(
        "find_duplicate_symbols", library="Lib", schematics=[str(world.project)]
    )
    assert result["groups"][0]["members"][0]["usage_count"] == 2
