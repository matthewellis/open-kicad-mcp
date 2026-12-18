# SPDX-License-Identifier: Apache-2.0
"""Library tables: registration, nesting, variables and errors."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .conftest import World, pin, symbol


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


def names(result: dict[str, Any]) -> list[str]:
    return [row["nickname"] for row in result["libraries"]]


async def test_scn_sc_lib_001(tools: Tools, world: World, tmp_path: Path) -> None:
    (tmp_path / "A.pretty").mkdir()
    world.table(world.config / "fp-lib-table", [("A", str(tmp_path / "A.pretty"))])
    world.table(tmp_path / "config/9.0/fp-lib-table", [("B", "/nope/B.pretty")])
    result = await tools.ok("list_footprint_libraries", scope="global")
    assert names(result) == ["A"]
    row = result["libraries"][0]
    assert (row["scope"], row["exists"], row["shadowed"]) == ("global", True, False)
    assert result["global_table_source"] == "user"


async def test_scn_sc_lib_002_reading(tools: Tools, world: World) -> None:
    world.table(world.template / "fp-lib-table", [("X", "/nope/X.pretty"), ("Y", "/nope/Y.pretty")])
    result = await tools.ok("list_footprint_libraries")
    assert names(result) == ["X", "Y"]
    assert result["global_table_source"] == "kicad_template"
    assert (await tools.ok("list_footprint_libraries", include_missing=False))["count"] == 0
    assert list(world.config.iterdir()) == []


@pytest.mark.parametrize(
    ("tool", "table", "folder", "suffix"),
    [
        ("list_footprint_libraries", "fp-lib-table", "FOOTPRINT", "pretty"),
        ("list_symbol_libraries", "sym-lib-table", "SYMBOL", "kicad_sym"),
    ],
)
async def test_scn_sc_lib_003(
    tools: Tools, world: World, tool: str, table: str, folder: str, suffix: str
) -> None:
    if suffix == "pretty":
        (world.footprints / "Resistor_SMD.pretty").mkdir()
    else:
        world.symbol_library(world.symbols / "Resistor_SMD.kicad_sym")
    uris = [
        (n, f"${{KICAD10_{folder}_DIR}}/{n}.{suffix}") for n in ("Resistor_SMD", "Two", "Three")
    ]
    world.table(world.template / table, uris)
    top = world.config / table
    world.table(top, [("KiCad", f"${{KICAD10_TEMPLATE_DIR}}/{table}", "Table")])
    result = await tools.ok(tool)
    assert names(result) == ["Resistor_SMD", "Two", "Three"]
    first = result["libraries"][0]
    assert first["uri"] == uris[0][1]
    assert first["resolved_path"].endswith(f"/Resistor_SMD.{suffix}")
    assert first["via_table"] == ["KiCad"]
    assert [row["exists"] for row in result["libraries"]] == [True, False, False]
    assert result["warnings"] == []

    world.table(top, [("Self", str(top), "Table"), ("After", "/nope")])
    result = await tools.ok(tool)
    assert names(result) == ["After"]
    assert codes(result) == ["table_cycle"]

    # table-1 is at depth 1, so the rows of table-5 are too deep.
    nested = [world.root / f"nest{i}" / table for i in range(6)]
    world.table(top, [("T1", str(nested[1]), "Table")])
    for i in range(1, 6):
        rows = [(f"L{i}", "/nope")]
        rows += [(f"T{i + 1}", str(nested[i + 1]), "Table")] if i < 5 else []  # type: ignore[list-item]
        world.table(nested[i], rows)
    result = await tools.ok(tool)
    assert names(result) == ["L1", "L2", "L3", "L4"]
    assert codes(result) == ["table_depth_limit"]


async def test_scn_sc_lib_004_visible_immediately(tools: Tools, world: World) -> None:
    """A row written by hand stands in for register_footprint_library, a later milestone."""
    project = str(world.project)
    world.footprint(world.project / "local.pretty/X_TEST.kicad_mod")
    before = await tools.ok("search_footprints", query="X_TEST", project=project)
    assert before["total_matches"] == 0
    world.table(world.project / "fp-lib-table", [("local", "${KIPRJMOD}/local.pretty")])
    listed = await tools.ok("list_footprint_libraries", project=project, include_counts=True)
    assert names(listed) == ["local"]
    assert listed["libraries"][0]["footprint_count"] == 1
    found = await tools.ok("search_footprints", query="X_TEST", project=project)
    assert [r["lib_id"] for r in found["results"]] == ["local:X_TEST"]
    info = await tools.ok("get_footprint_info", footprint="local:X_TEST", project=project)
    assert info["name"] == "X_TEST"


async def test_scn_sc_lib_005(tools: Tools, world: World) -> None:
    world.table(world.config / "sym-lib-table", [("G", "/nope/G.kicad_sym")])
    library = world.symbol_library(world.project / "P.kicad_sym", symbol("A", pin("1")))
    world.table(world.project / "sym-lib-table", [("P", "${KIPRJMOD}/P.kicad_sym")])
    project = str(world.project / "p.kicad_pro")
    assert (await tools.ok("list_symbol_libraries", scope="project"))["count"] == 0
    both = await tools.ok("list_symbol_libraries", project=project, include_counts=True)
    assert [(r["nickname"], r["scope"]) for r in both["libraries"]] == [
        ("P", "project"),
        ("G", "global"),
    ]
    assert [(r["layout"], r["symbol_count"]) for r in both["libraries"]] == [
        ("file", 1),
        ("unknown", None),
    ]
    world.table(world.project / "sym-lib-table", [("G", str(library))])
    both = await tools.ok("list_symbol_libraries", project=project)
    assert [(r["scope"], r["shadowed"]) for r in both["libraries"]] == [
        ("project", False),
        ("global", True),
    ]


async def test_scn_sc_lib_010_and_011(tools: Tools, world: World) -> None:
    world.symbol_library(world.project / "a.kicad_sym")
    (world.project / "sym-lib-table").write_text(
        "(sym_lib_table (version 7)\n"
        '  (lib (name a)(type Kicad)(uri ${KIPRJMOD}/a.kicad_sym)(options "")(descr "x")(hidden))\n'
        '  (lib (name "b")(type "KiCad")(uri "/nope/b.kicad_sym")(options "")'
        '(descr "Caps (X7R) 50V")(disabled))\n'
        '  (lib (name "c")(type "KiCad")(uri "${UNDEFINED}/c.kicad_sym")(options "")(descr ""))\n)'
    )
    result = await tools.ok(
        "list_library_table", table_type="symbol", project=str(world.project / "p.kicad_pro")
    )
    assert (result["entry_count"], result["missing_count"], result["format_version"]) == (3, 2, 7)
    a, b, c = result["entries"]
    assert a["exists"]
    assert a["hidden"]
    assert not a["disabled"]
    assert b["description"] == "Caps (X7R) 50V"
    assert b["disabled"]
    assert c["unresolved_variables"] == ["UNDEFINED"]
    assert c["resolved_path"] is None
    assert result["revision"].startswith("r1:")
    by_path = await tools.ok(
        "list_library_table", table_type="symbol", table_path=result["table_path"]
    )
    assert by_path == result
    # KiCad does not load disabled libraries.
    listed = await tools.ok("list_symbol_libraries", project=str(world.project))
    assert names(listed) == ["a", "c"]


async def test_list_library_table_counts_nested_rows(tools: Tools, world: World) -> None:
    world.table(world.template / "fp-lib-table", [("X", "/nope/X"), ("Y", "/nope/Y")])
    nested = "${KICAD9_TEMPLATE_DIR}/fp-lib-table"  # an older version's variable still works
    world.table(world.config / "fp-lib-table", [("KiCad", nested, "Table"), ("Z", "/nope/Z")])
    result = await tools.ok("list_library_table", table_type="footprint", scope="global")
    assert [e["included_library_count"] for e in result["entries"]] == [2, None]
    assert (result["table_reference_count"], result["referenced_library_count"]) == (1, 2)


async def test_list_library_table_design_blocks(tools: Tools, world: World) -> None:
    (world.project / "blocks.kicad_blocks").mkdir()
    (world.project / "design-block-lib-table").write_text(
        '(design_block_lib_table (version 7) (lib (name "blocks")(type "KiCad")'
        '(uri "${KIPRJMOD}/blocks.kicad_blocks")(options "")(descr "")))'
    )
    result = await tools.ok(
        "list_library_table", table_type="design_block", project=str(world.project)
    )
    assert result["entries"][0]["exists"]


async def test_scn_sc_lib_016(tools: Tools, world: World) -> None:
    board = world.project / "p.kicad_pcb"
    board.write_text("(kicad_pcb (version 20260206))")
    for path in (board, world.table(world.project / "fp-lib-table", [])):
        error = await tools.fail("list_library_table", table_type="symbol", table_path=str(path))
        assert (error["kind"], error["field"]) == ("invalid_argument", "table")
    assert board.read_text() == "(kicad_pcb (version 20260206))"
    error = await tools.fail("list_library_table", table_type="symbol", scope="global")
    assert error["kind"] == "not_found"
    assert str(world.config) in error["searched"]
    assert str(world.template) in error["searched"]
    error = await tools.fail("list_library_table", table_type="symbol")
    assert (error["kind"], error["field"]) == ("invalid_argument", "project")
    error = await tools.fail("list_library_table", table_type="bad")
    assert (error["kind"], error["field"]) == ("invalid_argument", "table_type")


async def test_broken_tables(tools: Tools, world: World) -> None:
    table = world.config / "fp-lib-table"
    table.write_text("(fp_lib_table (lib")
    error = await tools.fail("list_footprint_libraries")
    assert (error["kind"], error["field"], error["path"]) == (
        "invalid_argument",
        "table",
        str(table),
    )
    searched = await tools.ok("search_footprints", query="x")
    assert codes(searched) == ["table_unreadable"]
    table.write_text(
        '(fp_lib_table (lib (name "n")) (lib (name "Gone")(type "Table")(uri "/nope/t")))'
    )
    assert codes(await tools.ok("list_footprint_libraries")) == [
        "table_row_skipped",
        "table_unreadable",
    ]


async def test_scan_dirs_and_paths(tools: Tools, world: World, tmp_path: Path) -> None:
    for name in ("b.pretty", "a.pretty", "other"):
        (tmp_path / "scan" / name).mkdir(parents=True)
    result = await tools.ok(
        "list_footprint_libraries", scan_dirs=[str(tmp_path / "scan"), str(tmp_path / "gone")]
    )
    assert [(r["nickname"], r["scope"]) for r in result["libraries"]] == [
        ("a", "scanned"),
        ("b", "scanned"),
    ]
    assert codes(result) == ["scan_dir_missing"]
    error = await tools.fail("list_footprint_libraries", scan_dirs=["/usr"])
    assert error["kind"] == "path_not_allowed"
    error = await tools.fail("list_footprint_libraries", project=str(tmp_path / "gone"))
    assert error["kind"] == "not_found"
    # Any file inside the project finds it.
    (world.project / "sub").mkdir()
    (world.project / "sub/child.kicad_sch").write_text("")
    world.table(world.project / "fp-lib-table", [("L", "x.pretty")])
    result = await tools.ok(
        "list_footprint_libraries", project=str(world.project / "sub/child.kicad_sch")
    )
    # A relative URI starts from the table's folder.
    assert result["libraries"][0]["resolved_path"] == str((world.project / "x.pretty").resolve())
