# SPDX-License-Identifier: Apache-2.0
"""The schematic mutation wrapper: a refused edit writes nothing, an edit changes only itself."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import pytest
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.documents import blank_schematic, new_uuid
from open_kicad_mcp.kicad.edits import apply_undo, plan_undo
from open_kicad_mcp.kicad.safety import edit_ids
from open_kicad_mcp.kicad.schematic.edit import (
    CLOSE_SCHEMATIC_EDITOR,
    DesignEdit,
    SheetEdit,
    edit_design,
    edit_schematic,
    read_schematic,
)
from open_kicad_mcp.kicad.sexpr import build, parse
from tests.kicad.board_fakes import context
from tests.kicad.test_ipc import FakeKiCad, fake
from tests.tools.schematic.builder import Design

__all__ = ["fake"]


@pytest.fixture(params=[9, 10])
def sheet(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    design = Design(tmp_path, major=request.param)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.label("A", (50.8, 46.99))
    design.root.label("B", (50.8, 54.61))
    return design.write()


def add_wire(edit: SheetEdit) -> str:
    points = build("pts", build("xy", 50.8, 46.99), build("xy", 20.32, 46.99))
    return edit.add(build("wire", points)).value_of("uuid") or ""


def join_nets(edit: SheetEdit) -> None:
    points = build("pts", build("xy", 50.8, 46.99), build("xy", 50.8, 54.61))
    edit.add(build("wire", points))


async def refused(path: Path, plan: Any = add_wire, **options: Any) -> OkmError:
    before = path.read_bytes()
    with pytest.raises(OkmError) as caught:
        await edit_schematic(context(path.parent), str(path), plan, **options)
    assert path.read_bytes() == before
    assert not [p for p in path.parent.iterdir() if ".tmp" in p.name]
    return caught.value


async def test_edit_changes_only_itself(sheet: Path) -> None:
    before, ctx = sheet.read_text(), context(sheet.parent)
    result = await edit_schematic(ctx, str(sheet), add_wire)
    after = sheet.read_text()
    start, end = after.index("(wire"), after.index(result.value)
    tail = after.index("\n\t)", end) + 3
    assert after[:start].rstrip() + after[tail:] == before
    assert [w.value_of("uuid") for w in result.root.find_all("wire")] == [result.value]
    assert result.fields() == {
        "schematic": str(sheet),
        "revision": file_revision(sheet.read_bytes()),
        "changed": True,
    }
    assert len(edit_ids(sheet.parent)) == 1


async def test_merge_is_refused_without_any_check_by_the_plan(sheet: Path) -> None:
    error = await refused(sheet, join_nets)
    assert (error.kind, error.reason) == (ErrorKind.PLAN_BLOCKED, "net_merge")
    reason = error.fields["reasons"][0]
    assert (reason["code"], reason["nets"]) == ("net_merge", ["A", "B"])
    assert reason["at"] in ({"x": 50.8, "y": 46.99}, {"x": 50.8, "y": 54.61})
    result = await edit_schematic(
        context(sheet.parent), str(sheet), join_nets, allow_net_merge=True
    )
    assert result.changed
    assert result.root.find("wire") is not None


async def test_merge_by_renaming_a_label_is_refused(sheet: Path) -> None:
    def rename(edit: SheetEdit) -> None:
        edit.graph().labels[0].node.set(0, "B")

    reason = (await refused(sheet, rename)).fields["reasons"][0]
    assert (reason["code"], reason["nets"]) == ("net_merge", ["A", "B"])
    assert reason["at"] == {"x": 50.8, "y": 46.99}


async def test_second_name_on_a_named_net_is_refused(sheet: Path) -> None:
    def label(edit: SheetEdit) -> None:
        extra = edit.graph().labels[0].node.copy()
        extra.set(0, "NEW")
        extra.set_child("uuid", new_uuid())
        edit.add(extra)

    error = await refused(sheet, label)
    assert error.reason == "net_merge"
    assert error.fields["reasons"][0]["nets"] == ["A", "NEW"]


async def test_merge_in_one_of_several_sheets_is_refused(tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("child.kicad_sch")
    design.root.box("Child", child, (100, 100))
    child.label("A", (50.8, 46.99))
    child.label("B", (50.8, 54.61))
    paths = [design.write(), child.path]
    before = [p.read_bytes() for p in paths]

    def plan(edit: DesignEdit) -> None:
        add_wire(edit.sheet(paths[0]))
        join_nets(edit.sheet(paths[1]))

    with pytest.raises(OkmError) as caught:
        await edit_design(context(tmp_path), plan)
    assert caught.value.fields["path"] == str(child.path)
    assert [p.read_bytes() for p in paths] == before


async def test_further_checks_see_both_sides(sheet: Path) -> None:
    def check(edit: SheetEdit) -> None:
        wires = (len(edit.before.wires), len(edit.graph().wires))
        raise OkmError(ErrorKind.PLAN_BLOCKED, "refused", wires=wires)

    def plan(edit: SheetEdit) -> None:
        add_wire(edit)
        edit.checks.append(check)

    assert (await refused(sheet, plan)).fields["wires"] == (0, 1)


async def test_no_change_and_dry_run_write_nothing(sheet: Path) -> None:
    before, ctx = sheet.read_bytes(), context(sheet.parent)

    def undo_itself(edit: SheetEdit) -> None:
        edit.remove(edit.add(build("junction", build("at", 1, 1))))

    result = await edit_schematic(ctx, str(sheet), undo_itself)
    assert not result.changed
    assert result.sheet.revision == file_revision(before)
    planned = await edit_schematic(ctx, str(sheet), add_wire, dry_run=True)
    assert planned.changed
    assert planned.root.find("wire") is not None
    assert sheet.read_bytes() == before


async def test_refusals(sheet: Path) -> None:
    error = await refused(sheet, expected_revision="r1:" + "0" * 32)
    assert (error.kind, error.reason) == (ErrorKind.CONFLICT, "revision_mismatch")
    lock = sheet.with_name(f"~{sheet.name}.lck")
    lock.write_text("")
    error = await refused(sheet)
    assert (error.kind, error.reason) == (ErrorKind.NOT_PERMITTED, "file_open_in_kicad")
    assert "schematic editor" in error.message
    assert error.hint == CLOSE_SCHEMATIC_EDITOR
    assert error.fields["lock_file"] == str(lock)
    assert await read_schematic(context(sheet.parent), str(sheet))
    lock.unlink()
    missing = sheet.with_name("none.kicad_sch")
    with pytest.raises(OkmError) as caught:
        await edit_schematic(context(sheet.parent), str(missing), add_wire)
    assert caught.value.fields["what"] == "file"
    sheet.write_text("(kicad_sch (version")
    assert (await refused(sheet)).reason == "unparseable_schematic"


async def test_file_changed_while_planning(sheet: Path) -> None:
    def plan(edit: SheetEdit) -> None:
        add_wire(edit)
        sheet.write_bytes(sheet.read_bytes() + b"\n")

    with pytest.raises(OkmError) as caught:
        await edit_schematic(context(sheet.parent), str(sheet), plan)
    assert caught.value.kind is ErrorKind.CONFLICT
    assert b"(wire" not in sheet.read_bytes()


async def test_parallel_edits_queue(sheet: Path) -> None:
    ctx = context(sheet.parent)

    async def one(x: int) -> None:
        def plan(edit: SheetEdit) -> None:
            edit.add(build("junction", build("at", x, 1)))

        await edit_schematic(ctx, str(sheet), plan)

    async with anyio.create_task_group() as group:
        for x in range(8):
            group.start_soon(one, x)
    assert sheet.read_bytes().count(b"(junction") == 8


async def test_several_sheets_are_one_edit(tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("child.kicad_sch")
    design.root.box("Child", child, (100, 100))
    paths = [design.write(), child.path]
    before = [p.read_bytes() for p in paths]

    def plan(edit: DesignEdit) -> None:
        for path in paths:
            edit.sheet(path).add(build("junction", build("at", 1, 1)))

    result = await edit_design(context(tmp_path), plan)
    assert list(result.changed) == paths
    assert all(p.read_bytes() != b for p, b in zip(paths, before, strict=True))
    assert len(edit_ids(tmp_path)) == 1
    assert not list((tmp_path / ".okm" / "journal").glob("*.json"))


async def test_open_over_ipc_is_refused(
    sheet: Path, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{fake.path}")
    folder = str(sheet.parent)

    def documents(_: object) -> commands.GetOpenDocumentsResponse:
        reply = commands.GetOpenDocumentsResponse()
        document = reply.documents.add()
        document.type = DocumentType.DOCTYPE_SCHEMATIC
        document.project.path = folder
        document.project.name = "p"
        return reply

    fake.handlers["GetOpenDocuments"] = documents
    error = await refused(sheet)
    assert (error.kind, error.reason) == (ErrorKind.NOT_PERMITTED, "file_open_in_kicad")
    assert error.message.startswith("KiCad's schematic editor has p open")
    assert error.hint == CLOSE_SCHEMATIC_EDITOR
    folder = str(sheet.parent / "elsewhere")
    await edit_schematic(context(sheet.parent), str(sheet), add_wire)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return Design(tmp_path).write()


def step(edit: DesignEdit) -> None:
    """Change a sheet, create one and change the project file."""
    root = edit.ctx.settings.allowed_roots[0]
    edit.sheet(root / "p.kicad_sch").add(build("junction", build("at", 1, 1)))
    edit.create(root / "sub" / "new.kicad_sch", blank_schematic(page=None))
    old = (root / "p.kicad_pro").read_bytes()
    edit.file(root / "p.kicad_pro", file_revision(old), old + b"\n")


def contents(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*.kicad_*")
        if not p.is_relative_to(root / "data") and ".okm" not in p.parts
    }


async def test_created_sheet_and_project_file_are_one_step(project: Path) -> None:
    root, ctx = project.parent, context(project.parent)
    before = contents(root)
    planned = await edit_design(ctx, step, dry_run=True)
    assert contents(root) == before
    assert len(planned.changed) == 2
    result = await edit_design(ctx, step)
    new = root / "sub" / "new.kicad_sch"
    assert result.changed[new].revision == file_revision(new.read_bytes())
    after = contents(root)
    assert after["p.kicad_pro"] == before["p.kicad_pro"] + b"\n"
    assert after["p.kicad_sch"] != before["p.kicad_sch"]
    assert len(edit_ids(root)) == 1
    policy = ctx.settings.backup_policy
    assert policy is not None
    roots = ctx.settings.allowed_roots
    plan = plan_undo(root, policy=policy, allowed_roots=roots)
    apply_undo(plan, lock_dir=ctx.settings.lock_dir, policy=policy, allowed_roots=roots)
    assert contents(root) == before


@pytest.mark.parametrize("last", ["p.kicad_pro", "new.kicad_sch"])
async def test_failure_halfway_restores_everything(
    project: Path, last: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from open_kicad_mcp.kicad import safety

    before, real, done = contents(project.parent), safety._apply, list[str]()

    def apply(change: safety.FileChange) -> None:
        if change.path.name == last:
            raise OkmError(ErrorKind.CONFLICT, "injected")
        real(change)
        done.append(change.path.name)

    monkeypatch.setattr(safety, "_apply", apply)
    with pytest.raises(OkmError, match="injected"):
        await edit_design(context(project.parent), step)
    assert done
    assert contents(project.parent) == before
    assert not edit_ids(project.parent)


async def test_sheet_that_appears_while_planning_is_kept(project: Path) -> None:
    new = project.with_name("new.kicad_sch")
    before = project.read_bytes()

    for others in (False, True):
        new.unlink(missing_ok=True)

        def plan(edit: DesignEdit, others: bool = others) -> None:
            if others:
                edit.sheet(project).add(build("junction", build("at", 1, 1)))
            edit.create(new, blank_schematic())
            new.write_text("mine")

        with pytest.raises(OkmError) as caught:
            await edit_design(context(project.parent), plan)
        assert caught.value.kind is ErrorKind.CONFLICT
        assert (new.read_text(), project.read_bytes()) == ("mine", before)


async def test_new_files_that_are_refused(project: Path, tmp_path_factory: Any) -> None:
    root, outside = project.parent, tmp_path_factory.mktemp("outside")
    (root / "link").symlink_to(outside)
    (root / "dangling.kicad_sch").symlink_to(outside / "x.kicad_sch")

    async def fails(plan: Any) -> OkmError:
        with pytest.raises(OkmError) as caught:
            await edit_design(context(root), plan)
        assert not list(outside.iterdir())
        return caught.value

    def creating(name: str) -> Any:
        return lambda edit: edit.create(root / name, blank_schematic())

    def writing(name: str, before: str | None) -> Any:
        return lambda edit: edit.file(root / name, before, b"{}")

    for name in ("link/x.kicad_sch", "../x.kicad_sch", "dangling.kicad_sch"):
        assert (await fails(creating(name))).kind is ErrorKind.PATH_NOT_ALLOWED
    assert (await fails(creating("x.kicad_pcb"))).reason == "unsupported_extension"
    assert (await fails(creating("p.kicad_sch"))).reason == "target_exists"
    assert (await fails(writing("link/x.kicad_pro", None))).kind is ErrorKind.PATH_NOT_ALLOWED
    for name in ("p.kicad_sch", "p.kicad_prl", "p.json"):
        assert (await fails(writing(name, None))).reason == "unsupported_extension"
    # A board can go with the sheets, but only as the revision that was read.
    assert (await fails(writing("p.kicad_pcb", "r1:" + "0" * 32))).kind is ErrorKind.CONFLICT
    stale = await fails(writing("p.kicad_pro", "r1:" + "0" * 32))
    assert stale.kind is ErrorKind.CONFLICT
    assert (await fails(writing("p.kicad_pro", None))).kind is ErrorKind.CONFLICT


async def test_new_sheet_with_a_short_is_refused(project: Path) -> None:
    def plan(edit: DesignEdit) -> None:
        sheet = edit.create(project.with_name("new.kicad_sch"), blank_schematic())
        for text in ("A", "B"):
            sheet.add(build("label", text, build("at", 50.8, 46.99, 0)))

    with pytest.raises(OkmError) as caught:
        await edit_design(context(project.parent), plan)
    assert (caught.value.kind, caught.value.reason) == (ErrorKind.PLAN_BLOCKED, "net_merge")
    assert caught.value.fields["reasons"][0]["nets"] == ["A", "B"]
    assert not project.with_name("new.kicad_sch").exists()


@pytest.mark.parametrize("wired", [False, True])
async def test_copy_may_keep_the_shorts_of_its_source(tmp_path: Path, wired: bool) -> None:
    """Two labels on one net are legal, so only names that the source keeps apart are refused."""
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    for text, y in (("A", 46.99), ("ALIAS", 46.99), ("B", 54.61)):
        design.root.label(text, (50.8, y))
    root, ctx = design.write(), context(tmp_path)
    new = root.with_name("new.kicad_sch")

    def plan(edit: DesignEdit) -> None:
        source = edit.sheet(root)
        copy = edit.create(new, parse(root.read_bytes()), source=source.graph())
        if wired:
            join_nets(copy)

    if wired:
        with pytest.raises(OkmError) as caught:
            await edit_design(ctx, plan)
        assert caught.value.fields["reasons"][0]["nets"] == ["A", "ALIAS", "B"]
        assert not new.exists()
    else:
        assert list((await edit_design(ctx, plan)).changed) == [new]
        assert ctx.warnings == ["nets_with_several_names"]
