# SPDX-License-Identifier: Apache-2.0
"""The sch_hierarchy tools without KiCad."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import embedded_files
from open_kicad_mcp.kicad.edits import apply_undo, plan_undo
from open_kicad_mcp.kicad.schematic.hierarchy import walk_hierarchy
from open_kicad_mcp.kicad.sexpr import Document, Node, build, parse, sym
from tests.helpers import Tools
from tests.kicad.schematic.test_sheet_uses import amplifier, entries, uses_of

from .builder import Design

Json = dict[str, Any]
ZERO = "00000000-0000-0000-0000-000000000000"


def codes(body: Json) -> set[str]:
    return {w["code"] for w in body["warnings"]}


def load(path: Path) -> Document:
    return parse(path.read_bytes(), path=path)


def tree(folder: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in folder.rglob("*.kicad_*") if p.suffix != ".lck"}


def box_node(path: Path, name: str) -> Node:
    for box in load(path).root.find_all("sheet"):
        if any(p.get(1) == name for p in box.find_all("property")):
            return box
    raise AssertionError(name)


def undo(tools: Tools, folder: Path) -> None:
    settings = tools.server.settings
    policy, roots = settings.backup_policy, settings.allowed_roots
    plan = plan_undo(folder, policy=policy, allowed_roots=roots)
    apply_undo(plan, lock_dir=settings.lock_dir, policy=policy, allowed_roots=roots)


def lock(path: Path) -> Path:
    file = path.with_name(f"~{path.name}.lck")
    file.write_text("{}")
    return file


# Files and pages


async def test_scn_sc_sch_540_create_sheet_and_page(tools: Tools, tmp_path: Path) -> None:
    path = tmp_path / "a.kicad_sch"
    body = await tools.ok("create_schematic", path=str(path), paper="A3", portrait=True)
    assert (body["width_mm"], body["height_mm"]) == (297, 420)
    assert body["format_version"] >= 20250925
    assert body["uuid"] not in ("", ZERO)
    root = load(path).root
    library = root.find("lib_symbols")
    assert library is not None
    assert not list(library.nodes())
    before = path.read_bytes()
    error = await tools.fail("create_schematic", path=str(path))
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    assert path.read_bytes() == before
    error = await tools.fail("create_schematic", path=str(tmp_path / "b"), paper="Letter")
    assert error["kind"] == "invalid_argument"
    assert not (tmp_path / "b.kicad_sch").exists()

    path.write_bytes(before.replace(b"\n", b"\r\n"))
    body = await tools.ok("set_schematic_page", schematic=str(path), paper="A4")
    assert (body["width_mm"], body["height_mm"], body["portrait"]) == (297, 210, False)
    data = path.read_bytes()
    assert data.count(b"\n") == data.count(b"\r\n") > 5
    body = await tools.ok(
        "set_schematic_page", schematic=str(path), paper="User", width_mm=200, height_mm=100
    )
    assert (body["width_mm"], body["height_mm"]) == (200, 100)
    assert '(paper "User" 200 100)' in path.read_text()
    again = await tools.ok(
        "set_schematic_page", schematic=str(path), paper="User", width_mm=200, height_mm=100
    )
    assert again["changed"] is False
    assert again["revision"] == body["revision"]


async def test_create_schematic_needs_a_folder(tools: Tools, tmp_path: Path) -> None:
    error = await tools.fail("create_schematic", path=str(tmp_path / "no" / "a.kicad_sch"))
    assert (error["kind"], error["what"]) == ("not_found", "directory")


async def test_content_outside_the_page_is_reported(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    design.root.symbol("R", "R1", (250, 50.8))
    root = str(design.write())
    body = await tools.ok("set_schematic_page", schematic=root, paper="A5")
    assert "content_outside_frame" in codes(body)
    assert body["content_outside_frame"]["x2"] > body["width_mm"]


async def test_scn_sc_inv_sch_045_title_block_and_drawing_sheet(
    tools: Tools, tmp_path: Path
) -> None:
    root = Design(tmp_path / "p").write()
    project = root.with_suffix(".kicad_pro")
    (root.parent / "frame.kicad_wks").write_text("(kicad_wks)")
    body = await tools.ok(
        "set_schematic_page",
        schematic=str(root),
        title_block={"title": "Amp", "revision": "B", "comments": {"9": "last"}},
        drawing_sheet="frame.kicad_wks",
    )
    block = body["title_block"]
    assert (block["title"], block["revision"], block["comments"]) == ("Amp", "B", {"9": "last"})
    stored = json.loads(project.read_text())["schematic"]["page_layout_descr_file"]
    assert stored == body["drawing_sheet"] == "frame.kicad_wks"
    assert body["changed"]
    assert body["project_revision"]

    body = await tools.ok(
        "set_schematic_page", schematic=str(root), title_block={"title": None, "date": "2026-01-02"}
    )
    block = body["title_block"]
    assert (block["title"], block["date"], block["revision"]) == (None, "2026-01-02", "B")

    before = tree(root.parent)
    lock(root)
    error = await tools.fail(
        "set_schematic_page", schematic=str(root), title_block={"title": "X"}, drawing_sheet=None
    )
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert tree(root.parent) == before


async def test_the_published_title_block_has_a_title(tools: Tools, tmp_path: Path) -> None:
    """A rebuild found no title member: it is in the schema that clients see, and it works."""
    schema = await tools.schema("set_schematic_page")
    block = schema["$defs"][schema["properties"]["title_block"]["anyOf"][0]["$ref"].split("/")[-1]]
    assert {"title", "date", "revision", "company", "comments"} <= block["properties"].keys()
    root = Design(tmp_path / "p", name="titled").write()
    body = await tools.ok("set_schematic_page", schematic=str(root), title_block={"title": "Amp"})
    assert body["title_block"]["title"] == "Amp"
    assert '(title "Amp")' in root.read_text("utf-8")


async def test_embedding_a_drawing_sheet(tools: Tools, tmp_path: Path) -> None:
    """It goes into the root sheet, also when a child is named, with one undo step."""
    root = amplifier(tmp_path / "p").write()
    frame = root.parent / "frame.kicad_wks"
    frame.write_text("(kicad_wks)")
    before = tree(root.parent)
    args = {
        "schematic": str(root.parent / "amp.kicad_sch"),
        "drawing_sheet": "frame.kicad_wks",
        "embed_drawing_sheet": True,
    }
    body = await tools.ok("set_schematic_page", **args)
    assert body["drawing_sheet"] == "kicad-embed://frame.kicad_wks"
    assert body["changed"]
    after = tree(root.parent)
    assert {p.name for p in after if after[p] != before[p]} == {"p.kicad_sch", "p.kicad_pro"}
    stored = embedded_files.find(load(root).root, "frame.kicad_wks")
    assert (stored.kind, embedded_files.unpack(stored)) == ("worksheet", b"(kicad_wks)")
    again = await tools.ok("set_schematic_page", **args)
    assert again["changed"] is False
    assert tree(root.parent) == after

    frame.write_text("(kicad_wks (setup))")
    assert (await tools.ok("set_schematic_page", **args))["changed"]
    assert len(embedded_files.read(load(root).root)) == 1
    undo(tools, root.parent)
    assert tree(root.parent) == {**after, frame: frame.read_bytes()}

    other = load(root)
    embedded_files.add(other.root, embedded_files.pack("x.kicad_wks", "other", b"x"))
    root.write_bytes(other.to_bytes())
    (root.parent / "x.kicad_wks").write_text("(kicad_wks)")
    before = tree(root.parent)
    error = await tools.fail("set_schematic_page", **{**args, "drawing_sheet": "x.kicad_wks"})
    assert (error["kind"], error["reason"]) == ("conflict", "name_exists")
    assert tree(root.parent) == before


async def test_page_arguments_that_make_no_sense(tools: Tools, tmp_path: Path) -> None:
    root = str(Design(tmp_path / "p").write())
    for arguments in (
        {},
        {"width_mm": 100},
        {"paper": "User"},
        {"paper": "A4", "width_mm": 100},
        {"title_block": {"comments": {"10": "x"}}},
        {"drawing_sheet": "frame.txt"},
        {"paper": "A4", "embed_drawing_sheet": True},
    ):
        error = await tools.fail("set_schematic_page", schematic=root, **arguments)
        assert error["kind"] == "invalid_argument", arguments


# Sheet boxes


async def test_scn_sc_sch_541_add_sheet_create_child(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    args = {"schematic": str(root)}
    body = await tools.ok(
        "add_hierarchical_sheet", **args, sheet_file="power.kicad_sch", sheet_name="Power", x=51
    )
    assert body["created_child_file"]
    assert not body["reused_existing_file"]
    assert [p["page"] for p in body["pages"]] == ["2"]
    assert body["sheet"]["x"] == 50.8
    assert body["sheet"]["pins"] == []
    version = load(root).root.value_of("version")
    assert load(root.parent / "power.kicad_sch").root.value_of("version") == version
    body = await tools.ok("add_hierarchical_sheet", **args, sheet_file="b.kicad_sch", y=127)
    assert [p["page"] for p in body["pages"]] == ["3"]
    (root.parent / "sub").mkdir()
    body = await tools.ok("add_hierarchical_sheet", **args, sheet_file="sub/x.kicad_sch", x=152.4)
    assert body["sheetfile_property"] == "sub/x.kicad_sch"
    before = tree(root.parent)
    error = await tools.fail(
        "add_hierarchical_sheet", **args, sheet_file="c.kicad_sch", sheet_name="Power"
    )
    assert error["kind"] == "conflict"
    error = await tools.fail("add_hierarchical_sheet", **args, sheet_file=root.name)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "hierarchy_cycle")
    error = await tools.fail(
        "add_hierarchical_sheet", **args, sheet_file="b.kicad_sch", child_mode="create"
    )
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    error = await tools.fail(
        "add_hierarchical_sheet", **args, sheet_file="none.kicad_sch", child_mode="link"
    )
    assert error["kind"] == "not_found"
    assert tree(root.parent) == before
    design = walk_hierarchy(root)
    assert not design.problems
    assert len(design.instances) == 4


async def test_scn_sc_sch_542_link_existing_child(tools: Tools, tmp_path: Path) -> None:
    root = linked_amplifiers(tmp_path / "p")
    args = {"schematic": str(root), "sheet_file": "amp.kicad_sch", "child_mode": "link"}
    first = await tools.ok("add_hierarchical_sheet", **args, sheet_name="Amp")
    assert [c["reference"] for c in first["reference_changes"]] == ["R1"]
    second = await tools.ok("add_hierarchical_sheet", **args, sheet_name="Amp2", y=127)
    assert second["reused_existing_file"]
    assert second["patched_symbol_instances"] == 1
    assert [c["reference"] for c in second["reference_changes"]] == ["R2"]
    assert [p["page"] for p in second["pages"]] == ["3"]
    paths = {path: ref for (_, path), ref in entries(root.parent / "amp.kicad_sch").items()}
    uuid = load(root).root.value_of("uuid")
    assert paths[f"/{uuid}/{first['sheet']['uuid']}"] == "R1"
    assert paths[f"/{uuid}/{second['sheet']['uuid']}"] == "R2"


def linked_amplifiers(folder: Path, major: int = 10) -> Path:
    """An empty root beside a loose ``amp`` with R1 and the labels IN and OUT."""
    root = Design(folder, major=major).write()
    amp = Design(folder, name="amp", project=False, major=major)
    amp.root.symbol("R", "R1", (50.8, 50.8))
    amp.root.hlabel("IN", (50.8, 46.99))
    amp.root.hlabel("OUT", (50.8, 54.61))
    amp.write()
    return root


def powered(folder: Path) -> Path:
    """Power has IN on the left and OUT on the right, with a wire on OUT."""
    design = Design(folder)
    power = design.sheet("power.kicad_sch")
    power.hlabel("IN", (50.8, 50.8))
    power.hlabel("OUT", (76.2, 50.8))
    design.root.box("Power", power, (50.8, 50.8), [("IN", (50.8, 60.96)), ("OUT", (71.12, 60.96))])
    design.root.wire((71.12, 60.96), (101.6, 60.96))
    return design.write()


async def test_scn_sc_sch_543_edit_and_move_sheet(tools: Tools, tmp_path: Path) -> None:
    root = powered(tmp_path / "p")
    args = {"schematic": str(root), "sheet_name": "Power"}
    body = await tools.ok("move_hierarchical_sheet", **args, x=50.8, y=76.2)
    assert (body["x"], body["y"]) == (50.8, 76.2)
    assert {p["name"]: (p["x"], p["y"]) for p in body["pins"]} == {
        "IN": (50.8, 86.36),
        "OUT": (71.12, 86.36),
    }
    assert "detached_wire_ends" in codes(body)
    assert len(body["detached_wire_ends"]) == 1
    assert body["detached_wire_ends"][0]["x"] == 71.12

    body = await tools.ok(
        "edit_hierarchical_sheet", **args, new_name="PSU", width=40.64, height=20.32
    )
    assert body["changed_fields"] == ["name", "size"]
    assert [m["pin"] for m in body["pins_moved"]] == ["OUT"]
    assert body["pins_moved"] == [
        {"pin": "OUT", "from": {"x": 71.12, "y": 86.36}, "to": {"x": 91.44, "y": 86.36}}
    ]
    args["sheet_name"] = "PSU"
    for value in ("A1", "B2"):
        body = await tools.ok("edit_hierarchical_sheet", **args, properties={"Cell": value})
        assert body["properties"] == {"Cell": value}
        cell = next(p for p in box_node(root, "PSU").find_all("property") if p.get(0) == "Cell")
        hide = cell.find("hide")
        assert hide is not None
        assert hide.get(0) == "yes"
    body = await tools.ok("edit_hierarchical_sheet", **args, properties={"Cell": None})
    assert body["properties"] == {}
    assert body["changed"]
    for bad in ({"properties": {"Sheetfile": "x"}}, {}, {"width": 1, "height": 20}, {"x": 5}):
        error = await tools.fail("edit_hierarchical_sheet", **args, **bad)
        assert error["kind"] == "invalid_argument", bad


async def test_edit_with_the_same_values_changes_nothing(tools: Tools, tmp_path: Path) -> None:
    root = powered(tmp_path / "p")
    before = tree(root.parent)
    body = await tools.ok(
        "edit_hierarchical_sheet",
        schematic=str(root),
        sheet_name="Power",
        new_name="Power",
        new_file="power.kicad_sch",
        x=50.8,
        y=50.8,
        width=20.32,
        height=20.32,
        page_number="2",
        attributes={"in_bom": True},
    )
    assert body["changed"] is False
    assert body["changed_fields"] == []
    assert tree(root.parent) == before


async def test_scn_sc_sch_544_delete_and_renumber(tools: Tools, tmp_path: Path) -> None:
    root = linked_amplifiers(tmp_path / "p")
    args = {"schematic": str(root)}
    for name, file, y in (("Amp", "amp", 25.4), ("Amp2", "amp", 88.9), ("Power", "power", 152.4)):
        await tools.ok(
            "add_hierarchical_sheet",
            **args,
            sheet_file=f"{file}.kicad_sch",
            sheet_name=name,
            y=y,
        )
    body = await tools.ok("delete_hierarchical_sheet", **args, sheet_name="Amp2")
    assert body["child_file_preserved"]
    assert body["pruned_instance_entries"] == 1
    amp = root.parent / "amp.kicad_sch"
    assert amp.exists()
    stored = entries(amp, "p")
    assert list(stored.values()) == ["R1"]
    assert next(iter(stored))[1] == uses_of(root, "amp.kicad_sch")[0]

    dry = await tools.ok("renumber_sheet_pages", **args, dry_run=True)
    assert dry["renumbered_count"] == 1
    assert not dry["changed"]
    assert dry["files_written"] == []
    body = await tools.ok("renumber_sheet_pages", **args)
    assert [(p["sheet_name"], p["old_page"], p["page"]) for p in body["pages"]] == [
        ("", "1", "1"),
        ("Amp", "2", "2"),
        ("Power", "4", "3"),
    ]
    assert body["files_written"] == [str(root)]
    again = await tools.ok("renumber_sheet_pages", **args)
    assert again["changed"] is False
    assert again["renumbered_count"] == 0


async def test_renumber_goes_depth_first_through_repeated_sheets(
    tools: Tools, tmp_path: Path
) -> None:
    root = amplifier(tmp_path / "p").write()
    body = await tools.ok("renumber_sheet_pages", schematic=str(root))
    assert [(p["sheet_name"], p["page"]) for p in body["pages"]] == [
        ("", "1"),
        ("A", "2"),
        ("Inner", "3"),
        ("B", "4"),
        ("Inner", "5"),
    ]
    assert {Path(f).name for f in body["files_written"]} == {"p.kicad_sch", "amp.kicad_sch"}
    error = await tools.fail("renumber_sheet_pages", schematic=str(root.parent / "amp.kicad_sch"))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "not_a_root_sheet")


async def test_delete_one_of_two_uses_keeps_the_other(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    files = [root.parent / "amp.kicad_sch", root.parent / "inner.kicad_sch"]
    _, second = uses_of(root, "amp.kicad_sch")
    kept = {p: {k: v for k, v in entries(p).items() if k[1].startswith(second)} for p in files}
    body = await tools.ok("delete_hierarchical_sheet", schematic=str(root), sheet_name="A")
    assert body["detached_wire_ends"]
    assert {p: entries(p) for p in files} == kept
    # One undo step brings back the box and all the data.
    undo(tools, root.parent)
    assert len(entries(files[0])) == 2 * len(kept[files[0]])


async def test_delete_can_leave_the_instance_data(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    amp = root.parent / "amp.kicad_sch"
    before = amp.read_bytes()
    args = {"schematic": str(root), "prune_instances": False}
    error = await tools.fail("delete_hierarchical_sheet", **args, sheet_file="amp.kicad_sch")
    assert error["kind"] == "ambiguous_target"
    body = await tools.ok("delete_hierarchical_sheet", **args, sheet_name="A")
    assert body["pruned_instance_entries"] == 0
    assert amp.read_bytes() == before


async def test_scn_sc_sch_545_duplicate_sheet(tools: Tools, tmp_path: Path) -> None:
    root = linked_amplifiers(tmp_path / "p")
    args = {"schematic": str(root)}
    await tools.ok("add_hierarchical_sheet", **args, sheet_file="amp.kicad_sch", sheet_name="Amp")
    await tools.ok("import_sheet_pins", **args, sheet_name="Amp")
    copy = {**args, "source_sheet_name": "Amp", "new_sheet_name": "AmpB"}
    body = await tools.ok("duplicate_hierarchical_sheet", **copy, new_file="amp2.kicad_sch")
    assert (body["sheet"]["x"], body["sheet"]["y"]) == (71.12, 71.12)
    assert [p["page"] for p in body["pages"]] == ["3"]
    assert [p["name"] for p in body["sheet"]["pins"]] == ["IN", "OUT"]
    assert [c["reference"] for c in body["reference_changes"]] == ["R2"]
    old, new = (load(root.parent / f"amp{n}.kicad_sch").root for n in ("", "2"))
    ids = [{n.get(0) for n in r.walk() if n.head == "uuid"} for r in (old, new)]
    assert not ids[0] & ids[1]
    assert len(ids[0]) == len(ids[1])
    before = tree(root.parent)
    copy["new_sheet_name"] = "AmpC"
    error = await tools.fail("duplicate_hierarchical_sheet", **copy, new_file="amp2.kicad_sch")
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    assert tree(root.parent) == before


async def test_duplicate_shares_the_sheets_inside(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    body = await tools.ok(
        "duplicate_hierarchical_sheet",
        schematic=str(root),
        source_sheet_name="A",
        new_sheet_name="C",
        new_file="c.kicad_sch",
        x=127,
        y=127,
    )
    assert "nested_sheets_shared" in codes(body)
    references = [c["reference"] for c in body["reference_changes"]]
    assert set(references) - {"#PWR02"} == {"R6", "U3", "R8", "R10"}
    files = {Path(c["sheet_file"]).name for c in body["reference_changes"]}
    assert files == {"c.kicad_sch", "inner.kicad_sch"}
    assert set(body["revisions"]) == {
        str(root.parent / f"{n}.kicad_sch") for n in ("p", "c", "inner")
    }


async def test_repointing_a_box_moves_the_instance_data(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    loose = Design(root.parent, name="other", project=False)
    loose.root.symbol("R", "R2", (50.8, 50.8))
    other = loose.write()
    gone = uses_of(root, "amp.kicad_sch")[0]
    body = await tools.ok(
        "edit_hierarchical_sheet", schematic=str(root), sheet_name="A", new_file="other.kicad_sch"
    )
    assert body["changed_fields"] == ["file"]
    assert body["pruned_instance_entries"] == 7
    # R2 belonged to the use that went away, so it is free.
    assert [c["reference"] for c in body["reference_changes"]] == ["R2"]
    assert "duplicate_references" not in codes(body)
    assert gone not in (root.parent / "amp.kicad_sch").read_text()
    assert entries(other, "p") == {(body["reference_changes"][0]["symbol_uuid"], gone): "R2"}
    error = await tools.fail(
        "edit_hierarchical_sheet", schematic=str(root), sheet_name="B", new_file="p.kicad_sch"
    )
    assert error["reason"] == "hierarchy_cycle"


@pytest.mark.parametrize("kind", ["symlink", "hard", "dots"])
async def test_tools_refuse_a_sheet_inside_itself(tools: Tools, tmp_path: Path, kind: str) -> None:
    """Every tool that gives a box a file, with the ancestor under another name."""
    root = amplifier(tmp_path / "p").write()
    (root.parent / "sub").mkdir()
    link = root.parent / "link.kicad_sch"
    if kind == "symlink":
        link.symlink_to(root)
    elif kind == "hard":
        os.link(root, link)
    file = "sub/../p.kicad_sch" if kind == "dots" else link.name
    amp = str(root.parent / "amp.kicad_sch")
    before = tree(root.parent)
    for tool, arguments in (
        ("add_hierarchical_sheet", {"sheet_file": file}),
        ("edit_hierarchical_sheet", {"sheet_name": "Inner", "new_file": file}),
    ):
        error = await tools.fail(tool, schematic=amp, **arguments)
        assert (error["kind"], error["reason"]) == ("plan_blocked", "hierarchy_cycle")
    assert tree(root.parent) == before


async def test_scn_sc_sch_546_hierarchy_tree(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    power, inner = design.sheet("power.kicad_sch"), design.sheet("inner.kicad_sch")
    design.root.box("Power", power, (50.8, 50.8), [("OUT", (71.12, 60.96))])
    power.box("Inner", inner, (50.8, 50.8), page="4")
    design.root.box("Gone", design.sheet("x.kicad_sch"), (50.8, 101.6), file="gone.kicad_sch")
    root = design.write()
    full = await tools.ok("get_sheet_hierarchy", schematic=str(root))
    first, gone = full["root"]["children"]
    assert (first["name"], first["status"], first["page"]) == ("Power", "ok", "2")
    assert first["pins"] == [
        {"name": "OUT", "pin_type": "bidirectional", "side": "right", "x": 71.12, "y": 60.96}
    ]
    assert first["properties"]["Sheetfile"] == "power.kicad_sch"
    assert [c["name"] for c in first["children"]] == ["Inner"]
    assert (gone["status"], gone["file"]) == ("missing_file", "gone.kicad_sch")
    assert full["sheet_count"] == 3
    assert full["root"]["page"] == "1"
    one = await tools.ok(
        "get_sheet_hierarchy", schematic=str(root), recursive=False, sheet_name="Power"
    )
    assert one["root"]["children"] == [{**first, "children": []}]
    error = await tools.fail("get_sheet_hierarchy", schematic=str(root), sheet_name="Nope")
    assert error["kind"] == "not_found"


async def test_tree_reports_cycles_and_broken_files(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    amp = design.sheet("amp.kicad_sch")
    design.root.box("A", amp, (50.8, 50.8))
    amp.box("Loop", design.sheet("x.kicad_sch"), (50.8, 50.8), file="p.kicad_sch")
    design.root.box("Bad", design.sheet("bad.kicad_sch"), (50.8, 101.6))
    root = design.write()
    (root.parent / "bad.kicad_sch").write_text("(kicad_sch (oops")
    body = await tools.ok("get_sheet_hierarchy", schematic=str(root))
    first, bad = body["root"]["children"]
    assert first["children"][0]["status"] == "cycle"
    assert bad["status"] == "unparseable"


async def test_scn_sc_sch_547_child_format_follows_parent(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p", major=9).write()
    version = load(root).root.value_of("version")
    body = await tools.ok("create_schematic", path=str(root.parent / "a.kicad_sch"))
    assert "matched_project_format" in codes(body)
    assert str(body["format_version"]) == version
    await tools.ok("add_hierarchical_sheet", schematic=str(root), sheet_file="b.kicad_sch")
    for name in ("p", "a", "b"):
        assert load(root.parent / f"{name}.kicad_sch").root.value_of("version") == version


# Pins


def labelled(folder: Path) -> Path:
    design = Design(folder)
    child = design.sheet("child.kicad_sch")
    for name, shape, y in (
        ("VIN", "input", 50.8),
        ("VOUT", "output", 55.88),
        ("EN", "tri_state", 60.96),
    ):
        child.items.append(hierarchical(name, shape, y, design))
    design.root.box("Child", child, (50.8, 50.8))
    root = design.write()
    doc = load(root)
    box = doc.root.find("sheet")
    assert box is not None
    box.set_child("size", 81.28, 50.8)
    root.write_bytes(doc.to_bytes())
    return root


def hierarchical(name: str, shape: str, y: float, design: Design) -> Node:
    return build(
        "hierarchical_label",
        name,
        build("shape", sym(shape)),
        build("at", 50.8, y, 180),
        build("effects", build("font", build("size", 1.27, 1.27))),
        build("uuid", design.uid()),
    )


async def test_scn_sc_sch_548_import_sheet_pins(tools: Tools, tmp_path: Path) -> None:
    root = labelled(tmp_path / "p")
    args = {"schematic": str(root), "sheet_name": "Child"}
    body = await tools.ok("import_sheet_pins", **args, side="right")
    found = [(p["name"], p["pin_type"], p["x"], p["y"]) for p in body["imported_pins"]]
    assert found == [
        ("VIN", "input", 132.08, 53.34),
        ("VOUT", "output", 132.08, 55.88),
        ("EN", "tri_state", 132.08, 58.42),
    ]
    again = await tools.ok("import_sheet_pins", **args, side="left")
    assert again["imported_pins"] == []
    assert again["skipped_existing"] == ["VIN", "VOUT", "EN"]
    assert again["changed"] is False

    await tools.ok(
        "add_hierarchical_sheet",
        schematic=str(root),
        sheet_file="child.kicad_sch",
        sheet_name="Short",
        x=152.4,
        height=5.08,
    )
    before = tree(root.parent)
    error = await tools.fail("import_sheet_pins", schematic=str(root), sheet_name="Short")
    assert (error["kind"], error["reason"]) == ("plan_blocked", "edge_overflow")
    assert tree(root.parent) == before


async def test_scn_sc_sch_549_sheet_pin_edit_cycle(tools: Tools, tmp_path: Path) -> None:
    root = labelled(tmp_path / "p")
    args = {"schematic": str(root), "sheet_name": "Child"}
    new = {**args, "pin_name": "VIN", "pin_type": "input", "x": 63.5}
    error = await tools.fail("add_sheet_pin", **new, y=60.96, side="top")
    assert error["kind"] == "invalid_argument"
    assert "50.8" in error["message"]
    body = await tools.ok("add_sheet_pin", **new, y=50.8)
    assert (body["side"], body["child_label_exists"]) == ("top", True)
    error = await tools.fail("add_sheet_pin", **new, y=50.8)
    assert error["kind"] == "conflict"
    body = await tools.ok(
        "add_sheet_pin", **args, pin_name="X", pin_type="tri_state", x=50.8, y=63.5
    )
    assert (body["pin_type"], body["side"]) == ("tri_state", "left")
    assert "no_matching_hierarchical_label" in codes(body)
    body = await tools.ok("edit_sheet_pin", **args, pin_name="X", new_name="EN", pin_type="passive")
    assert body["changed_fields"] == ["name", "pin_type"]
    assert body["pin"]["name"] == "EN"
    body = await tools.ok("edit_sheet_pin", **args, pin_name="EN", side="left")
    assert (body["changed"], body["changed_fields"]) == (False, [])
    body = await tools.ok("edit_sheet_pin", **args, pin_name="EN", side="right")
    assert (body["pin"]["side"], body["pin"]["x"]) == ("right", 132.08)
    await tools.ok("delete_sheet_pin", **args, pin_name="EN")
    pins = [p.get(0) for p in box_node(root, "Child").find_all("pin")]
    assert pins == ["VIN"]
    error = await tools.fail("delete_sheet_pin", **args, pin_name="EN")
    assert (error["kind"], error["available"]) == ("not_found", ["VIN"])


async def test_deleting_a_pin_reports_the_loose_wire(tools: Tools, tmp_path: Path) -> None:
    root = powered(tmp_path / "p")
    body = await tools.ok(
        "delete_sheet_pin", schematic=str(root), sheet_name="Power", pin_name="OUT"
    )
    assert [(e["kind"], e["x"], e["y"]) for e in body["detached_wire_ends"]] == [
        ("wire", 71.12, 60.96)
    ]


async def test_a_pin_cannot_join_two_nets(tools: Tools, tmp_path: Path) -> None:
    """A wire ends on another one. They only touch, until a pin there joins them."""
    design = Design(tmp_path / "q")
    sheet = design.root
    sheet.box("C", design.sheet("c.kicad_sch"), (50.8, 50.8))
    sheet.wire((71.12, 40.64), (71.12, 81.28))
    sheet.wire((71.12, 60.96), (101.6, 60.96))
    sheet.label("A", (71.12, 40.64))
    sheet.label("B", (101.6, 60.96))
    path = design.write()
    before = path.read_bytes()
    args = {"schematic": str(path), "sheet_name": "C", "pin_type": "input", "x": 71.12}
    error = await tools.fail("add_sheet_pin", **args, pin_name="P", y=60.96)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "net_merge")
    assert path.read_bytes() == before
    await tools.ok("add_sheet_pin", **args, pin_name="P", y=66.04)


async def test_scn_sc_sch_550_validate_sheet_pins(tools: Tools, tmp_path: Path) -> None:
    root = mismatched(tmp_path / "p")
    body = await tools.ok("validate_sheet_pins", schematic=str(root))
    assert body["issue_count"] == 1
    assert body["sheets_checked"] == 1
    issue = body["issues"][0]
    assert issue["labels_without_pins"] == ["MISO"]
    assert issue["pins_without_labels"] == ["EXTRA"]
    assert issue["type_mismatches"] == [
        {"name": "CLK", "pin_type": "output", "label_shape": "input"}
    ]
    assert [(g["pin"], g["problem"], g["suggested"]) for g in issue["geometry"]] == [
        ("CS", "off_edge", {"x": 50.8, "y": 63.5})
    ]


def mismatched(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    child = design.sheet("child.kicad_sch")
    for name, y in (("MISO", 50.8), ("CLK", 55.88), ("CS", 60.96)):
        child.items.append(hierarchical(name, "input", y, design))
    pins = [("EXTRA", (50.8, 53.34)), ("CLK", (50.8, 58.42)), ("CS", (50.8, 63.5))]
    design.root.box("Child", child, (50.8, 50.8), pins)
    root = design.write()
    doc = load(root)
    box = doc.root.find("sheet")
    assert box is not None
    for pin in box.find_all("pin"):
        pin.set(1, sym("output" if pin.get(0) == "CLK" else "input"))
        if pin.get(0) == "CS":
            pin.set_child("at", 48.26, 63.5, 180)
    root.write_bytes(doc.to_bytes())
    return root


# Variants


def with_variants(root: Path, *names: str) -> Path:
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_text())
    data.setdefault("schematic", {})["variants"] = [{"name": n} for n in names]
    project.write_text(json.dumps(data, indent=2) + "\n")
    return project


async def test_scn_sc_sch_551_registry(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    project = root.with_suffix(".kicad_pro")
    before = project.read_bytes()
    body = await tools.ok("list_variants", project=str(project))
    assert body["variants"] == []
    assert body["components"] is None
    assert project.read_bytes() == before
    args = {"project": str(root.parent)}
    body = await tools.ok("create_variant", **args, name="Lite", description="cheap")
    assert body["variant"] == {"name": "Lite", "description": "cheap"}
    old, new = json.loads(before), json.loads(project.read_bytes())
    variants = new["schematic"].pop("variants")
    assert variants == [{"name": "Lite", "description": "cheap"}]
    assert json.dumps(new) == json.dumps(old | {"schematic": old.get("schematic", {})})
    after = project.read_bytes()
    for name, kind in (
        ("lite", "conflict"),
        ("< default >", "invalid_argument"),
        ("-x", "invalid_argument"),
        (" Lite", "invalid_argument"),
        ("", "invalid_argument"),
    ):
        assert (await tools.fail("create_variant", **args, name=name))["kind"] == kind, name
    error = await tools.fail("create_variant", **args, name="New", expected_revision="x")
    assert error["kind"] == "conflict"
    for path in (project, root, root.with_suffix(".kicad_pcb")):
        file = lock(path)
        error = await tools.fail("create_variant", **args, name="Pro")
        assert error["reason"] == "file_open_in_kicad", path
        file.unlink()
    assert project.read_bytes() == after


async def test_malformed_variant_lists_are_refused(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    project = root.with_suffix(".kicad_pro")
    for bad in ('{"schematic": []}', '{"schematic": {"variants": {}}}', "{"):
        project.write_text(bad)
        error = await tools.fail("list_variants", project=str(project))
        assert error["kind"] == "invalid_argument", bad
    project.write_bytes(b'\xef\xbb\xbf{"schematic": {"variants": [{"name": "A", "x": 1}]}}')
    body = await tools.ok("list_variants", project=str(project))
    assert body["variants"] == [{"name": "A", "description": "", "extra": {"x": 1}}]


async def test_scn_sc_sch_552_dnp_and_field_overrides(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    root = design.write()
    with_variants(root, "Lite")
    plain = root.read_bytes()
    args = {
        "project": str(root.parent),
        "schematic": str(root),
        "reference": "R1",
        "variant": "Lite",
    }

    async def change(**arguments: Any) -> Json:
        body = await tools.ok("set_component_variant", **args, **arguments)
        seen = await tools.ok("get_component_variant", **args)
        assert seen["units"] == body["units"]
        assert seen["revision"] == body["revision"]
        return body

    body = await change(dnp=True)
    assert body["changed"]
    assert body["units"][0]["dnp"] is True
    body = await change(dnp=False)
    assert body["changed"]
    assert body["units"][0]["dnp"] is None
    assert root.read_bytes() == plain
    body = await change(dnp=False)
    assert not body["changed"]
    assert root.read_bytes() == plain
    assert (await change(fields={"Value": "4k7"}))["units"][0]["fields"] == {"Value": "4k7"}
    assert (await change(fields={"Value": None}))["units"][0]["fields"] == {}
    assert root.read_bytes() == plain
    assert (await change(in_bom=False))["units"][0]["in_bom"] is False
    assert (await change(dnp=True))["units"][0]["in_bom"] is False
    assert (await change(reset=True))["changed"]
    assert root.read_bytes() == plain


async def test_scn_sc_sch_553_variant_refusals(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    design.root.symbol("R", "R1", (50.8, 50.8))
    root = design.write()
    with_variants(root, "Lite")
    before = tree(root.parent)
    args = {"project": str(root.parent), "schematic": str(root), "variant": "Lite"}
    part = {**args, "reference": "R1"}
    for arguments, kind in (
        ({"fields": {"Reference": "R5"}}, "invalid_argument"),
        ({"fields": {"NoSuchField": "x"}}, "not_found"),
        ({"fields": {"Value": "a\x07"}}, "invalid_argument"),
        ({"reset": True, "dnp": True}, "invalid_argument"),
        ({}, "invalid_argument"),
        ({"dnp": None}, "invalid_argument"),
        ({"dnp": True, "sheet_instance_path": "/x"}, "not_found"),
        ({"dnp": True, "expected_revision": "x"}, "conflict"),
    ):
        error = await tools.fail("set_component_variant", **part, **arguments)
        assert error["kind"] == kind, arguments
    for wrong in ({"variant": "Pro", "reference": "R1"}, {"variant": "Lite", "reference": "R9"}):
        error = await tools.fail("get_component_variant", **{**args, **wrong})
        assert error["kind"] == "not_found", wrong
    assert tree(root.parent) == before


async def test_scn_sc_sch_554_variants_across_instances_and_versions(
    tools: Tools, tmp_path: Path
) -> None:
    root = amplifier(tmp_path / "p").write()
    with_variants(root, "Lite")
    amp = root.parent / "amp.kicad_sch"
    uses = uses_of(root, "amp.kicad_sch")
    args = {"project": str(root.parent), "schematic": str(amp), "variant": "Lite"}
    # All three units of U2, in the second use of the sheet.
    body = await tools.ok("set_component_variant", **args, reference="U2", dnp=True)
    assert [(u["unit"], u["sheet_instance_path"]) for u in body["units"]] == [
        (n, uses[1]) for n in (1, 2, 3)
    ]
    body = await tools.ok("get_component_variant", **args, reference="U1")
    assert [u["dnp"] for u in body["units"]] == [None] * 3

    shared = Design(tmp_path / "s")
    child = shared.sheet("c.kicad_sch")
    child.symbol("R", "R1", (50.8, 50.8))  # one designator in both uses
    shared.root.box("A", child, (50.8, 50.8))
    shared.root.box("B", child, (50.8, 101.6))
    top = shared.write()
    with_variants(top, "Lite")
    args = {
        "project": str(top.parent),
        "schematic": "c.kicad_sch",
        "variant": "Lite",
        "reference": "R1",
    }
    body = await tools.ok("set_component_variant", **args, dnp=True)
    assert [u["dnp"] for u in body["units"]] == [True, True]
    path = uses_of(top, "c.kicad_sch")[1]
    body = await tools.ok("set_component_variant", **args, dnp=False, sheet_instance_path=path)
    assert {u["sheet_instance_path"]: u["dnp"] for u in body["units"]}[path] is None
    assert [u["dnp"] for u in body["units"]].count(True) == 1

    nine = Design(tmp_path / "n", major=9)
    nine.root.symbol("R", "R1", (50.8, 50.8))
    old = nine.write()
    with_variants(old, "Lite")
    before = tree(old.parent)
    args = {"project": str(old.parent), "schematic": str(old), "variant": "Lite"}
    for tool, arguments in (
        ("get_component_variant", {**args, "reference": "R1"}),
        ("set_component_variant", {**args, "reference": "R1", "dnp": True}),
        ("create_variant", {"project": str(old.parent), "name": "Pro"}),
        ("list_variants", {"project": str(old.parent), "variant": "Lite"}),
    ):
        error = await tools.fail(tool, **arguments)
        assert error["kind"] == "unsupported_capability", tool
        assert str(error["required_version"]).startswith("10"), tool
    assert tree(old.parent) == before


async def test_scn_sc_sch_555_resolved_variant_view(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    with_variants(root, "Lite")
    base = {"project": str(root.parent), "schematic": str(root)}
    await tools.ok("set_component_variant", **base, variant="Lite", reference="R1", dnp=True)
    with_variants(root, "Lite", "Old")
    await tools.ok("set_component_variant", **base, variant="Old", reference="R1", dnp=True)
    with_variants(root, "Lite")
    body = await tools.ok("list_variants", project=str(root.parent), variant="Lite")
    parts = {(p["reference"], p["unit"]): p for p in body["components"]}
    assert len(parts) == 13
    assert parts["R1", 1]["dnp"]
    assert parts["R1", 1]["overridden"] == ["dnp"]
    assert not any(p["dnp"] or p["overridden"] for key, p in parts.items() if key[0] != "R1")
    found = [(d["code"], d["reference"]) for d in body["diagnostics"]]
    assert found == [("unregistered_variant_in_schematic", "R1")]
    names = {Path(f).name for f in body["fingerprint"]["files"]}
    assert names == {"p.kicad_pro", "p.kicad_sch", "amp.kicad_sch", "inner.kicad_sch"}
    some = await tools.ok(
        "list_variants", project=str(root.parent), variant="Lite", references=["R1", "R99"]
    )
    assert len(some["components"]) == 1
    assert "references_not_found" in codes(some)


async def test_sheet_flags_of_a_variant(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    with_variants(root, "Lite")
    args = {"project": str(root.parent), "schematic": str(root), "variant": "Lite"}
    body = await tools.ok("set_component_variant", **args, sheet_name="B", dnp=True)
    path = uses_of(root, "amp.kicad_sch")[1]
    assert (body["sheet"], body["reference"]) == ("B", None)
    assert [(u["unit"], u["sheet_instance_path"], u["dnp"]) for u in body["units"]] == [
        (None, path, True)
    ]
    view = await tools.ok("list_variants", project=str(root.parent), variant="Lite")
    out = {p["reference"] for p in view["components"] if p["dnp"]}
    assert out == {"R4", "U2", "R5", "R9"}
    for arguments in (
        {"sheet_name": "B", "dnp": True, "fields": {"Value": "x"}},
        {"sheet_name": "B", "in_pos_files": False},
        {"sheet_name": "B", "reference": "R1", "dnp": True},
        {"dnp": True},
    ):
        error = await tools.fail("set_component_variant", **args, **arguments)
        assert error["kind"] == "invalid_argument", arguments
    body = await tools.ok("set_component_variant", **args, sheet_name="B", on_board=False)
    assert "sheet_on_board_ignored" in codes(body)


async def test_a_deleted_sheet_leaves_no_variant_data(tools: Tools, tmp_path: Path) -> None:
    """Unless the caller asks for that, and then the data is reported."""
    root = amplifier(tmp_path / "p").write()
    with_variants(root, "Lite")
    args = {"project": str(root.parent), "schematic": "amp.kicad_sch", "variant": "Lite"}
    await tools.ok("set_component_variant", **args, reference="R2", dnp=True)
    await tools.ok(
        "delete_hierarchical_sheet", schematic=str(root), sheet_name="A", prune_instances=False
    )
    body = await tools.ok("list_variants", project=str(root.parent))
    assert [d["code"] for d in body["diagnostics"]] == ["orphaned_override"]


async def test_a_copy_gets_the_variant_data_of_its_source(tools: Tools, tmp_path: Path) -> None:
    root = amplifier(tmp_path / "p").write()
    with_variants(root, "Lite")
    args = {"project": str(root.parent), "schematic": "amp.kicad_sch", "variant": "Lite"}
    await tools.ok("set_component_variant", **args, reference="R2", dnp=True)
    await tools.ok(
        "duplicate_hierarchical_sheet",
        schematic=str(root),
        source_sheet_name="A",
        new_sheet_name="C",
        new_file="c.kicad_sch",
    )
    view = await tools.ok("list_variants", project=str(root.parent), variant="Lite")
    assert {p["reference"] for p in view["components"] if p["dnp"]} == {"R2", "R6"}
