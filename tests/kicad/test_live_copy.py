# SPDX-License-Identifier: Apache-2.0
"""Copies of the board KiCad has open, made in a pretend KiCad: link rules, fallbacks, cleanup."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.proto.common import ApiRequest, ApiStatusCode
from kipy.proto.common.commands import editor_commands_pb2 as commands

from open_kicad_mcp.kicad.ipc import Endpoint, KiCadIpc, SeenLiveLatch
from open_kicad_mcp.kicad.live_copy import (
    UNSAVED,
    CheckedBoard,
    CopyError,
    board_for_check,
    link_inputs,
    make_copy,
)
from open_kicad_mcp.kicad_access import KiCadAccess
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import Settings
from open_kicad_mcp.toolsets import Notice
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools
from tests.tools.verification.fixtures import edit_board_file, uid, via

from .test_ipc import LOST, FakeKiCad

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")

LIVE_MARK = '(gr_text "ONLY IN KICAD"'


@pytest.fixture
def project(short_dir: Path) -> FixtureProject:
    return write_divider_project(short_dir / "p")


@pytest.fixture
def kicad(
    short_dir: Path, project: FixtureProject, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FakeKiCad]:
    server = FakeKiCad(short_dir / "s", project.board)
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(server.path))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{server.path}")
    yield server
    server.close()


def context(root: Path) -> ToolContext:
    settings = Settings(allowed_roots=(root,), data_dir=root / "data", ipc_timeout_s=30)
    warnings: list[Notice] = []

    def warn(code: str, message: str) -> None:
        warnings.append(Notice(code=code, message=message))

    fields = {"settings": settings, "kicad": KiCadAccess(settings), "warnings": warnings}
    return cast(ToolContext, SimpleNamespace(**fields, warn=warn))


def live_text(project: FixtureProject) -> str:
    """The board as KiCad shows it: the saved one with one more item."""
    text = project.board.read_text()
    return text.rstrip()[:-1] + f'\t{LIVE_MARK} (at 0 0) (layer "F.SilkS"))\n)\n'


def copying(
    project: FixtureProject, text: str | None = None, *, write: bool = True
) -> tuple[Callable[[Message], Message], list[commands.SaveCopyOfDocument]]:
    """A handler for SaveCopyOfDocument that writes what KiCad would, and its requests."""
    asked: list[commands.SaveCopyOfDocument] = []

    def answer(request: Message) -> Message:
        command = commands.SaveCopyOfDocument()
        cast(ApiRequest, request).message.Unpack(command)
        asked.append(command)
        target = Path(command.path)
        if write and target.parent.is_dir():
            target.write_text(text if text is not None else live_text(project))
            target.with_suffix(".kicad_pro").write_bytes(project.project.read_bytes())
        return Empty()

    return answer, asked


def snapshot(text: str) -> Callable[[Message], Message]:
    return lambda _: commands.SavedDocumentResponse(contents=text)


def add_inputs(project: FixtureProject) -> None:
    folder = project.folder
    (folder / "sub").mkdir()
    (folder / "sub" / "child.kicad_sch").write_text("(kicad_sch)")
    (folder / "sheet2.kicad_sch").write_text("(kicad_sch)")
    (folder / "fp-lib-table").write_text("(fp_lib_table)")
    (folder / "sym-lib-table").write_text("(sym_lib_table)")
    (folder / "models.3dshapes").mkdir()
    for name in (
        f"{project.name}.kicad_prl",
        f"{project.name}.kicad_dru",
        f"~{project.board.name}.lck",
        f"{project.board.name}-bak",
        f"_autosave-{project.board.name}",
    ):
        (folder / name).write_text("x")
    (folder / ".history").mkdir()
    (folder / f"{project.name}-backups").mkdir()


async def test_copy_is_made_linked_and_removed(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    add_inputs(project)
    (project.folder / f"~{project.board.name}.lck").unlink()
    handler, asked = copying(project)
    kicad.handlers["SaveCopyOfDocument"] = handler
    saved = project.board.read_bytes()
    ctx = context(short_dir)
    async with board_for_check(ctx, project.board) as checked:
        assert checked.source == "live_copy"
        assert checked.live
        assert checked.unsaved is None
        assert checked.original == project.board.resolve()
        folder = checked.board.parent
        assert checked.board.name == project.board.name
        assert LIVE_MARK in checked.board.read_text()
        assert not checked.board.is_symlink()
        assert folder.stat().st_mode & 0o777 == 0o700
        assert not folder.is_relative_to(project.folder.resolve())
        linked = {p.name for p in folder.iterdir() if p.is_symlink()}
        assert {
            "sub",
            "sheet2.kicad_sch",
            "fp-lib-table",
            "sym-lib-table",
            "models.3dshapes",
            f"{project.name}.kicad_sch",
        } <= linked
        for never in (
            f"{project.name}.kicad_prl",
            f"{project.name}.kicad_dru",
            f"~{project.board.name}.lck",
            f"{project.board.name}-bak",
            f"_autosave-{project.board.name}",
            ".history",
            f"{project.name}-backups",
        ):
            assert never not in linked, never
        assert not (folder / f"{project.name}.kicad_pro").is_symlink()
        assert (folder / "sub" / "child.kicad_sch").is_file()
        assert checked.outputs is not None
        assert checked.outputs.is_dir()
        assert checked.outputs.parent == folder.parent
        assert checked.outputs != folder
        assert checked.shown(f"{folder}/x.json") == f"{project.folder.resolve()}/x.json"
        root = folder.parent
    assert not root.exists()
    assert project.board.read_bytes() == saved
    [command] = asked
    assert Path(command.path) == folder / project.board.name
    assert Path(command.path).is_absolute()
    assert command.options.include_project
    assert not command.options.overwrite
    assert ctx.warnings == []


async def test_the_folder_goes_when_the_check_fails(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    kicad.handlers["SaveCopyOfDocument"] = copying(project)[0]
    roots: list[Path] = []

    async def failing() -> None:
        async with board_for_check(context(short_dir), project.board) as checked:
            roots.append(checked.board.parent.parent)
            raise RuntimeError("the check failed")

    with pytest.raises(RuntimeError):
        await failing()
    assert roots
    assert not roots[0].exists()


@pytest.mark.parametrize(
    ("answer", "unsaved"),
    [
        (ApiStatusCode.AS_UNHANDLED, "ipc_save_copy"),
        (ApiStatusCode.AS_BAD_REQUEST, "refused"),
        ("no_file", "wrote no copy"),
        ("empty_file", "wrote no copy"),
    ],
)
async def test_failed_copies_fall_back_to_the_saved_file(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path, answer: Any, unsaved: str
) -> None:
    if answer == "no_file":
        kicad.handlers["SaveCopyOfDocument"] = copying(project, write=False)[0]
    elif answer == "empty_file":
        kicad.handlers["SaveCopyOfDocument"] = copying(project, "")[0]
    else:
        kicad.handlers["SaveCopyOfDocument"] = lambda _: answer
    # KiCad shows more than the file holds: the fallback says so, and why there is no copy.
    kicad.handlers["SaveDocumentToString"] = snapshot(live_text(project))
    ctx = context(short_dir)
    before = set(Path(project.folder).iterdir())
    async with board_for_check(ctx, project.board) as checked:
        assert checked.source == "saved_file"
        assert checked.board == project.board.resolve()
        assert checked.outputs is None
        assert checked.unsaved is not None
        assert unsaved in checked.unsaved
        assert checked.shown("anything") == "anything"
        checked.warn(ctx)
        checked.warn(ctx)
    assert [w.code for w in ctx.warnings] == [UNSAVED]
    assert set(Path(project.folder).iterdir()) == before


async def test_a_failed_copy_of_a_saved_board_gives_no_warning(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    kicad.handlers["SaveCopyOfDocument"] = lambda _: ApiStatusCode.AS_UNHANDLED
    kicad.handlers["SaveDocumentToString"] = snapshot(project.board.read_text())
    async with board_for_check(context(short_dir), project.board) as checked:
        assert (checked.source, checked.unsaved) == ("saved_file", None)


async def test_a_copy_that_does_not_answer_is_given_up(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    kicad.handlers["SaveCopyOfDocument"] = lambda _: LOST
    started = time.monotonic()
    async with board_for_check(context(short_dir), project.board, timeout_s=0.5) as checked:
        assert checked.source == "saved_file"
        assert checked.unsaved is not None
        assert "made no copy" in checked.unsaved
    assert time.monotonic() - started < 5
    # The snapshot is not asked for after a timeout: KiCad is busy.
    assert "SaveDocumentToString" not in kicad.log


async def test_libraries_above_the_project_keep_the_saved_file(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    handler, asked = copying(project)
    kicad.handlers["SaveCopyOfDocument"] = handler
    kicad.handlers["SaveDocumentToString"] = snapshot(live_text(project))
    table = '(fp_lib_table (lib (name "x") (uri "${KIPRJMOD}/../libs/x.pretty")))'
    (project.folder / "fp-lib-table").write_text(table)
    async with board_for_check(context(short_dir), project.board) as checked:
        assert checked.source == "saved_file"
        assert checked.unsaved is not None
        assert "fp-lib-table" in checked.unsaved
    assert asked == []


async def test_a_board_kicad_does_not_hold(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    other = write_divider_project(short_dir / "other", name="other")
    handler, asked = copying(project)
    kicad.handlers["SaveCopyOfDocument"] = handler
    async with board_for_check(context(short_dir), other.board) as checked:
        assert (checked.source, checked.unsaved) == ("saved_file", None)
    # A lock file without an answer: the file may miss work in KiCad.
    (other.folder / f"~{other.board.name}.lck").write_text("{}")
    async with board_for_check(context(short_dir), other.board) as checked:
        assert checked.source == "saved_file"
        assert checked.unsaved is not None
        assert "lock file" in checked.unsaved
    assert asked == []


async def test_no_kicad_at_all(
    project: FixtureProject, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KICAD_API_SOCKET", raising=False)
    async with board_for_check(context(short_dir), project.board) as checked:
        assert (checked.source, checked.unsaved) == ("saved_file", None)
    # The sandbox refuses a socket it did not make: no copy, and no error.
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{short_dir / 'foreign'}")
    async with board_for_check(context(short_dir), project.board) as checked:
        assert checked.source == "saved_file"


async def test_the_saved_file_on_request(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    handler, asked = copying(project)
    kicad.handlers["SaveCopyOfDocument"] = handler
    kicad.handlers["SaveDocumentToString"] = snapshot(live_text(project))
    async with board_for_check(context(short_dir), project.board, live=False) as checked:
        assert checked.source == "saved_file"
        assert checked.unsaved is not None
        assert "unsaved changes" in checked.unsaved
    assert asked == []


async def test_make_copy_checks_its_path(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    handler, asked = copying(project)
    kicad.handlers["SaveCopyOfDocument"] = handler
    endpoint = Endpoint(str(kicad.path), "environment", None, str(kicad.path))
    ipc = KiCadIpc(endpoint, latch=SeenLiveLatch())
    identity = await ipc.identify_board(project.board)
    assert identity.document is not None
    folder = short_dir / "copies"
    folder.mkdir()
    bad = [
        Path("relative/board.kicad_pcb"),
        folder / "missing" / "board.kicad_pcb",
        folder / "sub" / ".." / "board.kicad_pcb",
    ]
    (folder / "taken.kicad_pcb").write_text("x")
    bad.append(folder / "taken.kicad_pcb")
    for target in bad:
        with pytest.raises(CopyError):
            await make_copy(ipc, identity.document, target)
    assert asked == []
    target = folder.resolve() / "board.kicad_pcb"
    await make_copy(ipc, identity.document, target)
    assert LIVE_MARK in target.read_text()
    await ipc.close()


def test_link_inputs_keeps_kicads_own_files(project: FixtureProject, short_dir: Path) -> None:
    add_inputs(project)
    folder = short_dir / "copy"
    folder.mkdir()
    (folder / project.board.name).write_text("copy")
    (folder / f"{project.name}.kicad_pro").write_text("{}")
    linked = link_inputs(project.folder, folder)
    assert project.board.name not in linked
    assert (folder / project.board.name).read_text() == "copy"
    assert not any(n.endswith((".kicad_pro", ".kicad_prl", ".kicad_dru", ".lck")) for n in linked)
    assert "sub" in linked
    assert (folder / "sub").is_symlink()
    assert {"fp-lib-table", "sym-lib-table", "sheet2.kicad_sch", "models.3dshapes"} <= set(linked)


def test_checked_board_warns_once() -> None:
    ctx = context(Path("/nonexistent"))
    board = CheckedBoard(Path("/a/b.kicad_pcb"), Path("/a/b.kicad_pcb"), "saved_file", None)
    board.warn(ctx)
    assert ctx.warnings == []


# A tool that reads the copy ------------------------------------------------------------------


async def test_via_audit_reads_the_copy(
    kicad: FakeKiCad, project: FixtureProject, short_dir: Path
) -> None:
    reference = short_dir / "old.kicad_pcb"
    reference.write_bytes(project.board.read_bytes())
    saved = project.board.read_bytes()
    live = short_dir / "live.kicad_pcb"
    live.write_bytes(saved)
    edit_board_file(live, lambda d: void(via(d, "/GND", (110, 97), "live")))
    kicad.handlers["SaveCopyOfDocument"] = copying(project, live.read_text())[0]
    tools = Tools(short_dir)
    result = await tools.ok("audit_via_nets", board=str(project.board), reference=str(reference))
    assert result["checked_source"] == "live_copy"
    assert result["added_count"] == 1
    assert result["added"][0]["uuid"] == uid("live")
    assert UNSAVED not in {w["code"] for w in result["warnings"]}
    assert project.board.read_bytes() == saved

    # Without a copy, the saved file is compared and the result says what it may miss.
    kicad.handlers["SaveCopyOfDocument"] = lambda _: ApiStatusCode.AS_UNHANDLED
    kicad.handlers["SaveDocumentToString"] = snapshot(live.read_text())
    result = await tools.ok("audit_via_nets", board=str(project.board), reference=str(reference))
    assert result["checked_source"] == "saved_file"
    assert result["added_count"] == 0
    assert UNSAVED in {w["code"] for w in result["warnings"]}


def void(_: object) -> None:
    return None
