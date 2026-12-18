# SPDX-License-Identifier: Apache-2.0
"""Designators of child sheets when a sheet box comes, goes or is copied (A-SCH-68, A-SCH-70)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design
from open_kicad_mcp.kicad.schematic.hierarchy import node_property, walk_hierarchy
from open_kicad_mcp.kicad.schematic.sheet_boxes import boxes, new_box
from open_kicad_mcp.kicad.schematic.sheet_uses import (
    Linker,
    ReferenceChange,
    child_tree,
    copy_sheet,
    entries_of,
    file_property,
    on_disk,
    prune,
)
from open_kicad_mcp.kicad.sexpr import build, parse, sym
from tests.kicad.board_fakes import context
from tests.tools.schematic.builder import Design, write_library

from .oracle import Nets, assert_same_nets, kicad_nets

BOX = (200000, 200000)


def amplifier(folder: Path, major: int = 10) -> Design:
    """``amp`` is used twice, and holds ``inner``, so that is used twice as well."""
    design = Design(folder, major=major)
    root, amp, inner = design.root, design.sheet("amp.kicad_sch"), design.sheet("inner.kicad_sch")
    root.symbol("R", "R1", (76.2, 54.61))
    root.wire((71.12, 50.8), (76.2, 50.8))
    root.box("A", amp, (50.8, 40.64), [("OUT", (71.12, 50.8))], page="2")
    root.box("B", amp, (50.8, 76.2), [("OUT", (71.12, 86.36))], page="3")
    amp.symbol("R", ["R2", "R4"], (50.8, 54.61))
    amp.hlabel("OUT", (50.8, 50.8))
    amp.power("GND", (50.8, 58.42))
    for unit, x in ((1, 76.2), (2, 101.6), (3, 127)):
        amp.symbol("OPAMP2", ["U1", "U2"], (x, 50.8), unit=unit)
    amp.box("Inner", inner, (50.8, 76.2), [("IN", (50.8, 86.36))], page="4")
    amp.wire((50.8, 86.36), (40.64, 86.36))
    amp.wire((40.64, 86.36), (40.64, 50.8))
    amp.wire((40.64, 50.8), (50.8, 50.8))
    inner.symbol("R", ["R3", "R5"], (50.8, 54.61))
    inner.hlabel("IN", (50.8, 50.8))
    inner.symbol("R", ["R7", "R9"], (50.8, 62.23))
    return design


async def edit(root: Path, plan: Callable[[DesignEdit], Any]) -> Any:
    return (await edit_design(context(root.parent), plan)).value


def add(parent: Path, child: Path, name: str = "New") -> Callable[[DesignEdit], Linker]:
    def plan(design: DesignEdit) -> Linker:
        sheet = design.sheet(parent)
        tree = child_tree(parent, child, design.ctx.settings.allowed_roots)
        owner = sheet.hierarchy
        box = new_box(name, file_property(parent, child), (1270000, 1270000), BOX, sheet.info)
        sheet.place(box.node)
        uses = [use.uuid_path for use in owner.uses(parent)]
        linker = Linker(design, owner)
        linker.number_pages(box.node, uses)
        known = owner.uses(child)
        linker.link(tree, uses, box.uuid, model=known[0].uuid_path if known else None)
        return linker

    return plan


def delete(parent: Path, name: str) -> Callable[[DesignEdit], int]:
    def plan(design: DesignEdit) -> int:
        sheet = design.sheet(parent)
        box = next(b for b in boxes(sheet.root) if b.name == name)
        tree = walk_hierarchy(parent.parent / box.file)
        uses = [f"{use.uuid_path}/{box.uuid}" for use in sheet.hierarchy.uses(parent)]
        count = prune(design, tree, uses)
        sheet.remove(box.node)
        return count

    return plan


def duplicate(parent: Path, name: str, new: Path) -> Callable[[DesignEdit], Linker]:
    def plan(design: DesignEdit) -> Linker:
        sheet = design.sheet(parent)
        owner = sheet.hierarchy
        source = next(b for b in boxes(sheet.root) if b.name == name)
        tree = child_tree(parent, parent.parent / source.file, design.ctx.settings.allowed_roots)
        copy = copy_sheet(tree, new)
        box = new_box("Copy", file_property(parent, new), (1270000, 1270000), BOX, sheet.info)
        sheet.place(box.node)
        uses = [use.uuid_path for use in owner.uses(parent)]
        linker = Linker(design, owner)
        linker.number_pages(box.node, uses)
        design.create(new, copy.document, source=SheetGraph(tree.root.root, {}))
        linker.link(tree, uses, box.uuid, model=f"{uses[0]}/{source.uuid}", copy=copy)
        return linker

    return plan


def entries(file: Path, project: str | None = None) -> dict[tuple[str, str], str]:
    """Designator or page of every symbol and box in every use."""
    root = parse(file.read_bytes(), path=file).root
    return {
        (item.value_of("uuid") or "", path): entry.value_of("reference")
        or entry.value_of("page")
        or ""
        for item in (*root.find_all("symbol"), *root.find_all("sheet"))
        for path, entry, owner in entries_of(item)
        if project in (None, owner.get(0))
    }


def uses_of(root: Path, name: str) -> list[str]:
    return [u.uuid_path for u in walk_hierarchy(root).instances if u.path.name == name]


def given(linker: Linker, file: Path) -> dict[str, set[str]]:
    """The new designators in a file, by use."""
    found: dict[str, set[str]] = {}
    for change in linker.changes:
        if change.sheet_file == file and not change.reference.startswith("#"):
            found.setdefault(change.sheet_instance_path, set()).add(change.reference)
    return found


# Entries in the files ---------------------------------------------------------------------------


async def test_a_new_use_only_adds_entries(tmp_path: Path) -> None:
    root = amplifier(tmp_path).write()
    amp, inner = tmp_path / "amp.kicad_sch", tmp_path / "inner.kicad_sch"
    before = {path: entries(path) for path in (amp, inner)}
    linker = await edit(root, add(root, amp))
    new = uses_of(root, "amp.kicad_sch")[-1]
    assert given(linker, amp) == {new: {"R6", "U3"}}
    nested = given(linker, inner)
    assert list(nested.values()) == [{"R8", "R10"}]
    for path, old in before.items():
        now = entries(path)
        assert {key: now[key] for key in old} == old
        assert all(key[1].startswith(new) for key in now.keys() - old.keys())
    pages = {u.page for u in walk_hierarchy(root).instances if u.uuid_path.startswith(new)}
    assert pages == {"5", "6"}


async def test_units_stay_together_per_use(tmp_path: Path) -> None:
    root = amplifier(tmp_path).write()
    linker = await edit(root, add(root, tmp_path / "amp.kicad_sch"))
    numbers = [c.reference for c in linker.changes if c.reference.startswith("U")]
    assert numbers == ["U3"] * 3


async def test_deleting_one_use_leaves_the_other_alone(tmp_path: Path) -> None:
    root = amplifier(tmp_path).write()
    files = [tmp_path / "amp.kicad_sch", tmp_path / "inner.kicad_sch"]
    first, second = uses_of(root, "amp.kicad_sch")
    kept = {p: {k: v for k, v in entries(p).items() if k[1].startswith(second)} for p in files}
    assert await edit(root, delete(root, "A")) == 7
    for path in files:
        assert entries(path) == kept[path]
        assert first not in path.read_text()


async def test_add_then_delete_gives_the_same_child_files(tmp_path: Path) -> None:
    root = amplifier(tmp_path).write()
    files = [tmp_path / "p.kicad_sch", tmp_path / "amp.kicad_sch", tmp_path / "inner.kicad_sch"]
    before = [path.read_bytes() for path in files]
    await edit(root, add(root, files[1]))
    assert [path.read_bytes() for path in files] != before
    await edit(root, delete(root, "New"))
    assert [path.read_bytes() for path in files] == before


async def test_other_projects_and_look_alike_paths_are_left_alone(tmp_path: Path) -> None:
    """Another project uses the child too, and a copied project has boxes with the same UUIDs."""
    root = amplifier(tmp_path).write()
    amp = tmp_path / "amp.kicad_sch"
    doc = parse(amp.read_bytes(), path=amp)
    box = uses_of(root, "amp.kicad_sch")[0].rpartition("/")[2]
    foreign = f"/0aa00000-0000-4000-8000-000000000001/{box}"
    for symbol in doc.root.find_all("symbol"):
        entry = build("path", foreign, build("reference", "R77"), build("unit", sym("1")))
        data = symbol.find("instances")
        assert data is not None
        data.append(build("project", "other", entry))
    amp.write_bytes(doc.to_bytes())
    before = entries(amp, "other")
    assert before
    await edit(root, add(root, amp))
    await edit(root, delete(root, "A"))
    assert entries(amp, "other") == before


async def test_a_renamed_project_keeps_its_list(tmp_path: Path) -> None:
    """Entries of this design under the project's old name are extended, not doubled."""
    root = amplifier(tmp_path).write()
    for path in tmp_path.glob("*.kicad_sch"):
        path.write_text(path.read_text().replace('(project "p"', '(project "old"'))
    amp = tmp_path / "amp.kicad_sch"
    await edit(root, add(root, amp))
    assert '(project "p"' not in amp.read_text()
    assert len(uses_of(root, "amp.kicad_sch")) == 3
    assert len(entries(amp, "old")) == 3 * 6


async def test_a_new_child_keeps_its_designators(tmp_path: Path) -> None:
    """A child from outside keeps its own numbers in its first use. The second gets new ones."""
    design = amplifier(tmp_path)
    root = design.write()
    other = Design(tmp_path / "lib", name="filter", project=False)
    other.root.symbol("R", "R50", (50.8, 50.8))
    other.root.symbol("R", "R1", (76.2, 50.8))
    filter_ = other.write()
    linker = await edit(root, add(tmp_path / "amp.kicad_sch", filter_))
    first, second = uses_of(root, "filter.kicad_sch")
    assert given(linker, filter_) == {first: {"R50", "R1"}, second: {"R6", "R8"}}
    assert linker.clashes == ["R1"]


async def test_a_copy_gets_new_uuids_and_leaves_the_source_alone(tmp_path: Path) -> None:
    root = amplifier(tmp_path).write()
    amp, new = tmp_path / "amp.kicad_sch", tmp_path / "amp2.kicad_sch"
    before, inner = amp.read_bytes(), entries(tmp_path / "inner.kicad_sch")
    linker = await edit(root, duplicate(root, "A", new))
    assert amp.read_bytes() == before
    use = uses_of(root, "amp2.kicad_sch")[0]
    assert given(linker, new) == {use: {"R6", "U3"}}
    now = entries(tmp_path / "inner.kicad_sch")
    assert {key: now[key] for key in inner} == inner
    assert all(key[1].startswith(use) for key in now.keys() - inner.keys())

    def ids(path: Path) -> list[str]:
        nodes = parse(path.read_bytes(), path=path).root.walk()
        return [n.get(0) or "" for n in nodes if n.head == "uuid"]

    assert len(ids(new)) == len(set(ids(new))) == len(ids(amp))
    assert not set(ids(new)) & set(ids(amp))
    assert {key[1] for key in entries(new)} == {use}
    symbols = parse(new.read_bytes(), path=new).root.find_all("symbol")
    assert {"R6", "U3"} <= {node_property(symbol, "Reference") for symbol in symbols}


async def test_a_copy_in_another_folder_still_finds_its_sheets(tmp_path: Path) -> None:
    root = amplifier(tmp_path).write()
    (tmp_path / "sub").mkdir()
    await edit(root, duplicate(root, "A", tmp_path / "sub" / "amp2.kicad_sch"))
    design = walk_hierarchy(root)
    assert not design.problems
    assert len(uses_of(root, "inner.kicad_sch")) == 3


# A sheet never contains itself ------------------------------------------------------------------


def chain(folder: Path) -> tuple[Path, Path, Path]:
    """p holds mid, mid holds leaf."""
    design = Design(folder)
    mid, leaf = design.sheet("mid.kicad_sch"), design.sheet("leaf.kicad_sch")
    design.root.box("Mid", mid, (50.8, 50.8))
    mid.box("Leaf", leaf, (50.8, 50.8))
    leaf.symbol("R", "R1", (50.8, 50.8))
    return design.write(), mid.path, leaf.path


def plain(path: Path) -> Path:
    return path


def relative(path: Path) -> Path:
    (path.parent / "sub").mkdir()
    return path.parent / "sub" / ".." / path.name


def symlink(path: Path) -> Path:
    link = path.parent / "link.kicad_sch"
    link.symlink_to(path)
    return link


def folder_link(path: Path) -> Path:
    link = path.parent / "loop"
    link.symlink_to(path.parent, target_is_directory=True)
    return link / path.name


def hard_link(path: Path) -> Path:
    link = path.parent / "hard.kicad_sch"
    os.link(path, link)
    return link


def other_case(path: Path) -> Path:
    other = path.with_name(path.name.upper().replace(".KICAD_SCH", ".kicad_sch"))
    if not other.exists():
        pytest.skip("this disk tells upper and lower case apart")
    return other


NAMES = [plain, relative, symlink, folder_link, hard_link, other_case]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("levels", [0, 1, 2])
async def test_no_name_lets_a_sheet_contain_itself(
    tmp_path: Path, levels: int, name: Callable[[Path], Path]
) -> None:
    files = chain(tmp_path)
    parent, child = files[2], name(files[2 - levels])
    before = {path: path.read_bytes() for path in files}
    with pytest.raises(OkmError) as caught:
        await edit(files[0], add(parent, child))
    assert (caught.value.kind, caught.value.reason) == (ErrorKind.PLAN_BLOCKED, "hierarchy_cycle")
    assert {path: path.read_bytes() for path in files} == before


@pytest.mark.parametrize("name", NAMES[2:])
async def test_links_inside_the_child_are_followed(
    tmp_path: Path, name: Callable[[Path], Path]
) -> None:
    """The child itself looks harmless. A box inside it leads back by another name."""
    files = chain(tmp_path)
    design = Design(tmp_path, name="new", project=False)
    back = file_property(design.root.path, name(files[1]))
    design.root.box("Back", design.sheet("unused.kicad_sch"), (50.8, 50.8), file=back)
    new = design.write()
    with pytest.raises(OkmError) as caught:
        await edit(files[0], add(files[1], new))
    assert caught.value.reason == "hierarchy_cycle"


async def test_a_child_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    files = chain(tmp_path)
    design = Design(tmp_path, name="new", project=False)
    design.root.box("X", design.sheet("bad.kicad_sch"), (50.8, 50.8))
    new = design.write()
    (tmp_path / "bad.kicad_sch").write_text("(kicad_sch (broken")
    with pytest.raises(OkmError) as caught:
        await edit(files[0], add(files[0], new))
    assert caught.value.reason == "child_tree_unreadable"


async def test_a_copy_cannot_become_its_own_missing_sheet(tmp_path: Path) -> None:
    files = chain(tmp_path)
    files[2].unlink()
    with pytest.raises(OkmError) as caught:
        await edit(files[0], duplicate(files[0], "Mid", files[2]))
    assert caught.value.reason == "hierarchy_cycle"
    assert not files[2].exists()


def test_the_disk_decides_the_spelling(tmp_path: Path) -> None:
    path = tmp_path / "Amp.kicad_sch"
    path.write_text("")
    assert on_disk(path) == path
    if (tmp_path / "amp.kicad_sch").exists():
        assert on_disk(tmp_path / "amp.kicad_sch") == path
    assert on_disk(tmp_path / "new" / "x.kicad_sch") == tmp_path / "new" / "x.kicad_sch"


# KiCad reads the same designators and nets ------------------------------------------------------


async def read(runner: CliRunner, root: Path) -> tuple[Nets, dict[tuple[str, str], str]]:
    """The nets, and the designator of every unit by the symbol and the boxes around it."""
    netlist = await export_netlist(runner, root)
    parts = {
        (uuid, part.sheet_uuid_path): part.reference
        for part in netlist.components
        for uuid in part.uuids
    }
    return kicad_nets(netlist), parts


async def problems(runner: CliRunner, root: Path) -> set[str]:
    """Kinds of ERC findings about designators and sheets."""
    report, _ = await run_erc(runner, root)
    found = {v.rule for v in report.violations}
    watched = {"duplicate_reference", "unannotated", "different_unit_value", "missing_unit"}
    watched |= {"hier_label_mismatch", "extra_units", "duplicate_sheet_names"}
    return found & watched


def told(changes: list[ReferenceChange], root: Path) -> dict[tuple[str, str], str]:
    """What the linker says, in the form of ``read``."""
    start = len(uses_of(root, root.name)[0])
    return {
        (c.symbol_uuid, c.sheet_instance_path[start:]): c.reference
        for c in changes
        if not c.reference.startswith("#")
    }


def with_another(nets: Nets, names: dict[str, str]) -> Nets:
    """The nets after a second set of parts joined, wired like the first but with no box pins."""
    found: Nets = {}
    for pins, name in nets.items():
        twins = frozenset((names[r], pin) for r, pin in pins if r in names)
        if name == "GND":
            found[pins | twins] = name
            continue
        found[pins] = name
        if twins:
            found[twins] = None
    return found


@pytest.mark.kicad
@pytest.mark.parametrize("how", ["add", "duplicate"])
async def test_kicad_reads_the_new_use(
    tmp_path: Path, runner: CliRunner, major: int, how: str
) -> None:
    write_library(tmp_path, ["R", "OPAMP2", "GND"], major=major)
    root = amplifier(tmp_path, major).write()
    nets, parts = await read(runner, root)
    assert len(parts) == 1 + 2 * (1 + 3 + 2)
    known = await problems(runner, root)
    amp = tmp_path / "amp.kicad_sch"
    plan = add(root, amp) if how == "add" else duplicate(root, "A", tmp_path / "a2.kicad_sch")
    linker = await edit(root, plan)
    now, after = await read(runner, root)
    assert after == parts | told(linker.changes, root)
    names = {"R2": "R6", "U1": "U3", "R3": "R8", "R7": "R10"}
    assert set(now) == set(with_another(nets, names))
    assert await problems(runner, root) <= known | {"hier_label_mismatch"}
    await assert_same_nets(runner, root)


@pytest.mark.kicad
async def test_kicad_keeps_the_other_use_after_a_delete(
    tmp_path: Path, runner: CliRunner, major: int
) -> None:
    write_library(tmp_path, ["R", "OPAMP2", "GND"], major=major)
    root = amplifier(tmp_path, major).write()
    nets, parts = await read(runner, root)
    start = len(uses_of(root, root.name)[0])
    gone = uses_of(root, "amp.kicad_sch")[0][start:]
    await edit(root, delete(root, "A"))
    now, after = await read(runner, root)
    assert after == {key: ref for key, ref in parts.items() if not key[1].startswith(gone)}
    left = set(after.values())
    expected = {frozenset(p for p in pins if p[0] in left) for pins in nets}
    assert set(now) == {pins for pins in expected if pins}
    await assert_same_nets(runner, root)


@pytest.mark.kicad
async def test_kicad_reads_a_child_in_a_sheet_used_twice(
    tmp_path: Path, runner: CliRunner, major: int
) -> None:
    """One box gives two uses, and the child comes from outside, without any instance data."""
    write_library(tmp_path, ["R", "OPAMP2", "GND"], major=major)
    root = amplifier(tmp_path, major).write()
    other = Design(tmp_path / "lib", name="filter", project=False, major=major)
    other.root.symbol("R", "R50", (50.8, 50.8))
    path = other.write()
    _, parts = await read(runner, root)
    linker = await edit(root, add(tmp_path / "amp.kicad_sch", path))
    _, after = await read(runner, root)
    assert after == parts | told(linker.changes, root)
    assert len(set(after.values())) == len({*parts.values()}) + 2


@pytest.mark.kicad
async def test_kicad_reads_a_renamed_project(tmp_path: Path, runner: CliRunner, major: int) -> None:
    write_library(tmp_path, ["R", "OPAMP2", "GND"], major=major)
    old = amplifier(tmp_path / "old", major).write()
    folder = tmp_path / "new"
    shutil.copytree(old.parent, folder)
    for suffix in (".kicad_sch", ".kicad_pro"):
        (folder / f"p{suffix}").rename(folder / f"q{suffix}")
    root = folder / "q.kicad_sch"
    _, parts = await read(runner, root)
    linker = await edit(root, add(root, folder / "amp.kicad_sch"))
    _, after = await read(runner, root)
    assert after == parts | told(linker.changes, root)
