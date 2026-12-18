# SPDX-License-Identifier: Apache-2.0
"""Registering libraries and editing library tables."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import parse_file
from tests.fixtures.generator import write_empty_project
from tests.helpers import Tools

from .conftest import World, pin, symbol


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


def files(folder: Path) -> set[str]:
    """Everything in the folder but the edit journal."""
    names = {p.relative_to(folder) for p in folder.rglob("*")}
    return {str(name) for name in names if name.parts[0] != ".okm"}


def table_args(world: World, kind: str = "symbol") -> dict[str, Any]:
    return {"table_type": kind, "project": str(world.project)}


async def rows(tools: Tools, world: World) -> list[dict[str, Any]]:
    return (await tools.ok("list_library_table", **table_args(world)))["entries"]


async def test_scn_sc_lib_002_and_016_no_global_table(tools: Tools, world: World) -> None:
    world.table(world.template / "fp-lib-table", [("X", "/nope/X.pretty")])
    path = str(world.root / "Y.pretty")
    error = await tools.fail("register_footprint_library", library_path=path, scope="global")
    assert error["kind"] == "not_found"
    assert str(world.config) in error["searched"]
    assert list(world.config.iterdir()) == []
    error = await tools.fail(
        "remove_library_table_entry", table_type="footprint", scope="global", nicknames=["X"]
    )
    assert error["kind"] == "not_found"


async def test_global_scope(world: World, tmp_path: Path) -> None:
    table = world.table(world.config / "fp-lib-table", [("X", "/nope/X.pretty")])
    before = table.read_bytes()
    inside = Tools(world.project, kicad_cli="/nope", allowed_roots=(world.project,))
    library = world.project / "L.pretty"
    args: dict[str, Any] = {"library_path": str(library), "scope": "global"}
    error = await inside.fail("register_footprint_library", **args)
    assert error["kind"] == "path_not_allowed"
    assert table.read_bytes() == before
    result = await Tools(tmp_path, kicad_cli="/nope").ok("register_footprint_library", **args)
    assert result["uri"] == str(library.resolve())  # global rows are absolute
    assert (result["state"], result["created_table"]) == ("inserted", False)


async def test_scn_sc_lib_004_and_017(tools: Tools, world: World) -> None:
    world.footprint(world.project / "lib/My.pretty/X_TEST.kicad_mod")
    project = str(world.project)
    args = {"library_path": str(world.project / "lib/My.pretty"), "project": project}
    result = await tools.ok("register_footprint_library", **args)
    assert result["uri"] == "${KIPRJMOD}/lib/My.pretty"
    assert result["nickname"] == "My"
    assert (result["state"], result["created_table"], result["changed"]) == ("inserted", True, True)
    table = world.project / "fp-lib-table"
    root = parse_file(table).root
    assert root.head == "fp_lib_table"
    assert root.value_of("version") == "7"
    listed = await tools.ok("list_footprint_libraries", project=project)
    assert [r["nickname"] for r in listed["libraries"]] == ["My"]
    found = await tools.ok("search_footprints", query="X_TEST", project=project)
    assert found["results"][0]["lib_id"] == "My:X_TEST"
    await tools.ok("get_footprint_info", footprint="My:X_TEST", project=project)
    before = table.read_bytes()
    result = await tools.ok("register_footprint_library", **args)
    assert (result["state"], result["changed"], result["warnings"]) == ("unchanged", False, [])
    assert table.read_bytes() == before


async def test_scn_sc_lib_018(tools: Tools, world: World) -> None:
    table = world.project / "fp-lib-table"
    text = (
        '(fp_lib_table\n  (version 7)\n  (lib (name "L")(type "KiCad")(uri "/old/L.pretty")'
        '(options "o=1")(descr "Mine"))\n)\n'
    )
    table.write_text(text)
    args = {"library_path": str(world.project / "L.pretty"), "project": str(world.project)}
    result = await tools.ok("register_footprint_library", **args)
    assert (result["state"], result["existing_uri"]) == ("unchanged", "/old/L.pretty")
    assert codes(result) == ["library_missing", "nickname_points_elsewhere"]
    assert table.read_text() == text
    result = await tools.ok("register_footprint_library", **args, replace_existing=True)
    assert (result["state"], result["uri"]) == ("updated", "${KIPRJMOD}/L.pretty")
    assert table.read_text() == text.replace("/old/L.pretty", "${KIPRJMOD}/L.pretty")


async def test_scn_sc_lib_019(tools: Tools, world: World) -> None:
    table = world.project / "sym-lib-table"
    row = '  (lib (name "A")(type "KiCad")(uri "/a")(options "")(descr ""))\n'
    table.write_text(f"(fp_lib_table (version 7)\n{row})\n")
    result = await tools.ok(
        "register_symbol_library",
        library_path=str(world.project / "B.kicad_sym"),
        project=str(world.project),
    )
    assert result["repaired_table_root"] is True
    assert result["state"] == "inserted"
    assert [r["name"] for r in await rows(tools, world)] == ["A", "B"]
    assert table.read_text().startswith(f"(sym_lib_table (version 7)\n{row}")


async def test_scn_sc_lib_020(tools: Tools, world: World) -> None:
    table = world.table(world.project / "fp-lib-table", [("X", "/a"), ("X", "/b")])
    before = table.read_bytes()
    error = await tools.fail(
        "register_footprint_library",
        library_path=str(world.project / "X.pretty"),
        project=str(world.project),
    )
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == "duplicate_nickname"
    assert table.read_bytes() == before
    args = table_args(world, "footprint")
    error = await tools.fail("set_library_table_uri", **args, nickname="X", uri="/c")
    assert error["reason"] == "duplicate_nickname"
    result = await tools.ok("remove_library_table_entry", **args, nicknames=["X"])
    assert len(result["removed"]) == 2
    assert result["remaining_count"] == 0


async def test_scn_sc_lib_021(tools: Tools, world: World) -> None:
    repo = world.root / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "hw").mkdir()
    (repo / "hw/p.kicad_pro").write_text("{}")
    outside = world.root / "else/Y.pretty"
    for folder, uri in (
        (repo / "libs/X.pretty", "${KIPRJMOD}/../libs/X.pretty"),
        (outside, outside.resolve().as_posix()),
    ):
        folder.mkdir(parents=True)
        result = await tools.ok(
            "register_footprint_library", library_path=str(folder), project=str(repo / "hw")
        )
        assert result["uri"] == uri


async def test_scn_sc_lib_022(tools: Tools, world: World) -> None:
    before = files(world.project)
    project, library = str(world.project), str(world.project / "L.pretty")
    cases: list[tuple[dict[str, Any], str]] = [
        ({"library_path": library}, "project"),
        ({"library_path": str(world.project / "L.lib"), "project": project}, "library_path"),
        ({"library_path": library, "project": project, "nickname": "a:b"}, "nickname"),
    ]
    for args, field in cases:
        error = await tools.fail("register_footprint_library", **args)
        assert (error["kind"], error["field"]) == ("invalid_argument", field)
    assert files(world.project) == before


async def test_scn_sc_lib_011(tools: Tools, world: World) -> None:
    table = world.project / "sym-lib-table"
    row = '  (lib (name "{0}")(type "KiCad")(uri "/{0}")(options "")(descr "{1}"))\n'
    table.write_text(
        "(sym_lib_table\n" + row.format("a", "Caps (X7R) 50V") + row.format("b", "") + ")\n"
    )
    await tools.ok("remove_library_table_entry", **table_args(world), nicknames=["b"])
    listed = await rows(tools, world)
    assert [(r["name"], r["description"]) for r in listed] == [("a", "Caps (X7R) 50V")]


async def test_scn_sc_lib_012_and_014(tools: Tools, world: World) -> None:
    table = world.project / "sym-lib-table"
    row = '  (lib (name "{0}")(type "KiCad")(uri "/{0}")(options "")(descr ""))\r\n'
    text = "(sym_lib_table\r\n  (version 7)\r\n" + row.format("a") + row.format("b") + ")\r\n"
    table.write_bytes(text.encode())
    before, args = files(world.project), table_args(world)
    result = await tools.ok("remove_library_table_entry", **args, nicknames=["a"], dry_run=True)
    assert [r["name"] for r in result["removed"]] == ["a"]
    assert result["changed"] is False
    assert result["remaining_count"] == 1
    assert table.read_bytes() == text.encode()
    error = await tools.fail("remove_library_table_entry", **args, nicknames=["zz"])
    assert error["kind"] == "not_found"
    assert error["candidates"] == ["a", "b"]
    assert table.read_bytes() == text.encode()
    result = await tools.ok("remove_library_table_entry", **args, nicknames=["a", "zz"])
    assert result["not_found"] == ["zz"]
    assert result["changed"] is True
    assert table.read_bytes() == text.replace(row.format("a"), "").encode()
    assert files(world.project) == before


async def test_scn_sc_lib_013(tools: Tools, world: World) -> None:
    world.table(world.project / "more/sym-lib-table", [(f"L{i}", "/nope") for i in range(5)])
    world.table(world.project / "sym-lib-table", [("T", "${KIPRJMOD}/more/sym-lib-table", "Table")])
    result = await tools.ok("remove_library_table_entry", **table_args(world), nicknames=["T"])
    assert result["table_references_removed"] == ["T"]
    assert result["referenced_library_count"] == 5
    assert codes(result) == ["table_reference_removed"]


async def test_scn_sc_lib_015(tools: Tools, world: World) -> None:
    table = world.table(world.project / "sym-lib-table", [("a", "/a"), ("b", "/b")])
    uri, args = "C:\\Libs\\New\\", table_args(world)
    before = table.read_bytes()
    plan = await tools.ok("set_library_table_uri", **args, nickname="a", uri=uri, dry_run=True)
    assert plan["changed"] is False
    assert plan["uri"] == uri
    assert table.read_bytes() == before
    result = await tools.ok("set_library_table_uri", **args, nickname="a", uri=uri)
    assert result["previous_uri"] == "/a"
    assert codes(result) == ["target_missing"]
    assert table.read_bytes() == before.replace(b'"/a"', b'"C:\\\\Libs\\\\New\\\\"')
    assert (await rows(tools, world))[0]["uri"] == uri


async def test_scn_sc_lib_016(tools: Tools, world: World) -> None:
    board = write_empty_project(world.root / "b").board
    before = board.read_bytes()
    args = {"table_type": "symbol", "nickname": "a", "uri": "/x"}
    error = await tools.fail("set_library_table_uri", **args, table_path=str(board))
    assert error["kind"] == "invalid_argument"
    assert board.read_bytes() == before
    error = await tools.fail("set_library_table_uri", **args)
    assert (error["kind"], error["field"]) == ("invalid_argument", "project")


async def test_scn_sc_inv_lib_037(tools: Tools, world: World) -> None:
    table = world.project / "sym-lib-table"

    def line(name: str, flag: str = "") -> str:
        fields = f'(name "{name}") (type "KiCad") (uri "/{name}") (options "") (descr "")'
        return f"\t(lib {fields}{flag})\n"

    def text(*lines: str) -> str:
        return "(sym_lib_table\n\t(version 7)\n" + "".join(lines) + ")\n"

    table.write_text(text(line("A"), line("B"), line("C")))
    args = table_args(world)
    await tools.ok("set_library_table_uri", **args, nickname="B", enabled=False)
    moved = await tools.ok("set_library_table_uri", **args, nickname="C", position="first")
    assert moved["position"] == 0
    await tools.ok("set_library_table_uri", **args, nickname="A", hidden=True)
    assert table.read_text() == text(line("C"), line("A", " (hidden)"), line("B", " (disabled)"))
    listed = await rows(tools, world)
    assert [(r["name"], r["disabled"], r["hidden"]) for r in listed] == [
        ("C", False, False),
        ("A", False, True),
        ("B", True, False),
    ]
    await tools.ok("set_library_table_uri", **args, nickname="B", enabled=True, position=2)
    assert table.read_text() == text(line("C"), line("A", " (hidden)"), line("B"))
    error = await tools.fail("set_library_table_uri", **args, nickname="B", position=3)
    assert error["reason"] == "out_of_range"
    error = await tools.fail("set_library_table_uri", **args, nickname="B")
    assert error["kind"] == "invalid_argument"


async def test_scn_sc_inv_lib_038(
    tools: Tools, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = world.symbol_library(world.project / "L.kicad_sym", symbol("A", pin("1")))
    second = world.table(world.project / "second/sym-lib-table", [("L", str(library))])
    top = world.project / "sym-lib-table"
    project = str(world.project)
    nested = {"library_path": str(second), "row_type": "table", "nickname": "More"}
    await tools.ok("register_symbol_library", project=project, **nested)
    listed = await tools.ok("list_symbol_libraries", project=project, scope="project")
    assert listed["libraries"][0]["via_table"] == ["More"]

    world.table(second, [("Back", str(top), "Table")])
    for path in (second, top):
        loop = {"library_path": str(path), "row_type": "table", "nickname": "Loop"}
        error = await tools.fail("register_symbol_library", project=project, **loop)
        assert error["reason"] == "table_cycle"

    eagle = {"library_path": str(world.project / "e.lbr"), "library_type": "Eagle"}
    await tools.ok("register_symbol_library", project=project, **eagle)
    assert (await rows(tools, world))[-1]["type"].lower() == "eagle"
    geda = {"library_path": str(world.project / "g"), "library_type": "GEDA"}
    error = await tools.fail("register_symbol_library", project=project, **geda)
    assert error["field"] == "library_type"

    async def nine() -> str:
        return "9.0.6"

    monkeypatch.setattr(tools.server.kicad, "cli_version", nine)
    error = await tools.fail("register_symbol_library", project=project, **nested)
    assert error["capability"] == "fmt_nested_lib_tables"
    error = await tools.fail(
        "set_library_table_uri", **table_args(world), nickname="More", hidden=True
    )
    assert error["capability"] == "fmt_lib_table_hidden"


async def test_design_block_table(tools: Tools, world: World) -> None:
    table = world.project / "design-block-lib-table"
    table.write_text(
        '(design_block_lib_table (version 7)\n (lib (name "a")(type "KiCad")(uri "/a")))\n'
    )
    args = table_args(world, "design_block")
    result = await tools.ok("set_library_table_uri", **args, nickname="a", uri="/b", hidden=True)
    assert result["uri"] == "/b"
    assert result["hidden"] is True


async def test_scn_sc_inv_lib_019(tools: Tools, world: World) -> None:
    library = world.project / "blocks.kicad_blocks"
    args = {"library_path": str(library), "project": str(world.project)}
    result = await tools.ok("register_design_block_library", **args, create=True)
    assert (result["state"], result["created_table"], result["warnings"]) == ("inserted", True, [])
    assert library.is_dir()
    assert result["uri"] == "${KIPRJMOD}/blocks.kicad_blocks"
    root = parse_file(world.project / "design-block-lib-table").root
    assert root.head == "design_block_lib_table"
    listed = await tools.ok("list_library_table", **table_args(world, "design_block"))
    assert [(e["name"], e["exists"]) for e in listed["entries"]] == [("blocks", True)]
    again = await tools.ok("register_design_block_library", **args)
    assert (again["state"], again["changed"]) == ("unchanged", False)
    other = {**args, "library_path": str(world.project / "later.kicad_blocks")}
    assert codes(await tools.ok("register_design_block_library", **other)) == ["library_missing"]
    assert not (world.project / "later.kicad_blocks").exists()
    error = await tools.fail(
        "register_design_block_library", **{**args, "library_path": "x.pretty"}
    )
    assert error["reason"] == "unsupported_extension"


async def test_table_is_protected(tools: Tools, world: World) -> None:
    table = world.table(world.project / "sym-lib-table", [("a", "/a")])
    args = {**table_args(world), "nickname": "a", "uri": "/b"}
    error = await tools.fail("set_library_table_uri", **args, expected_revision="r1:0")
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    table.with_name("~sym-lib-table.lck").write_text("{}")
    error = await tools.fail("set_library_table_uri", **args)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")


async def test_symdir_in_a_kicad_9_project(tools: Tools, world: World) -> None:
    folder = write_empty_project(world.root / "nine", major=9).project.parent
    (folder / "d.kicad_symdir").mkdir()
    result = await tools.ok(
        "register_symbol_library", library_path="d.kicad_symdir", project=str(folder)
    )
    assert codes(result) == ["symdir_requires_kicad_10"]


async def test_double_quotes_are_refused(tools: Tools, world: World) -> None:
    """KiCad 10 would skip the whole table."""
    table = world.table(world.project / "sym-lib-table", [("a", "/a")])
    before = table.read_bytes()
    for field in ("uri", "description", "options"):
        more = {field: 'x"y'}
        error = await tools.fail("set_library_table_uri", **table_args(world), nickname="a", **more)
        assert (error["field"], error["reason"]) == (field, "unsupported_character")
    error = await tools.fail(
        "register_symbol_library",
        library_path="b.kicad_sym",
        project=str(world.project),
        description='0.1" pitch',
    )
    assert error["field"] == "description"
    assert table.read_bytes() == before
