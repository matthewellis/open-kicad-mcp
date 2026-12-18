# SPDX-License-Identifier: Apache-2.0
"""A board change prepared for a transaction with other files."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardEdit, prepare_board_file
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.safety import FileChange, edit_ids, run_transaction
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design
from open_kicad_mcp.kicad.sexpr import build
from open_kicad_mcp.server import ToolContext
from tests.fixtures.generator import write_divider_project
from tests.kicad.board_fakes import context

from .inventory_board import write_inventory_board


def _rename(edit: BoardEdit) -> None:
    for footprint in edit.board.footprints():
        if reference_of(footprint) == "R1":
            node = next(p for p in footprint.find_all("property") if p.get(0) == "Reference")
            node.set(1, "R9")
            edit.updated.append((footprint, {}))


def test_prepared_board_is_not_written(tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    change, result = prepare_board_file(context(tmp_path), path, _rename, "rename")
    assert change is not None
    assert change.data is not None
    assert path.read_bytes() == before
    assert b'"R9"' in change.data
    assert result.changed
    nothing, same = prepare_board_file(context(tmp_path), path, lambda e: None, "nothing")
    assert nothing is None
    assert not same.changed


def test_transaction_refuses_a_board_changed_since_it_was_prepared(tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    ctx = context(tmp_path)
    change, _ = prepare_board_file(ctx, path, _rename, "rename")
    assert change is not None
    other = tmp_path / "notes.kicad_pro"
    other.write_text("{}")
    path.write_bytes(path.read_bytes() + b"\n")  # someone saves the board in between
    edited = path.read_bytes()
    with pytest.raises(OkmError) as caught:
        run_transaction(
            tmp_path,
            [FileChange(other, file_revision(other.read_bytes()), b"{}\n"), change],
            lock_dir=ctx.settings.lock_dir,
        )
    assert caught.value.reason == "revision_mismatch"
    assert path.read_bytes() == edited
    assert other.read_text() == "{}"


def _board_change(ctx: ToolContext, board: Path) -> FileChange:
    change, _ = prepare_board_file(ctx, board, _rename, "rename")
    assert change is not None
    return change


@pytest.mark.parametrize("stale", [False, True])
async def test_board_and_sheet_are_one_transaction(tmp_path: Path, stale: bool) -> None:
    project = write_divider_project(tmp_path / "p")
    ctx = context(tmp_path)
    write_inventory_board(tmp_path / "p", 10).replace(project.board)
    change = _board_change(ctx, project.board)
    if stale:
        project.board.write_bytes(project.board.read_bytes() + b"\n")
    files = [project.schematic, project.board]
    before = [p.read_bytes() for p in files]

    def plan(edit: DesignEdit) -> None:
        edit.sheet(project.schematic).add(build("junction", build("at", 1, 1)))
        assert change.data is not None
        edit.file(project.board, change.before, change.data)

    if stale:
        with pytest.raises(OkmError) as caught:
            await edit_design(ctx, plan)
        assert caught.value.reason == "revision_mismatch"
        assert [p.read_bytes() for p in files] == before
        return
    await edit_design(ctx, plan)
    assert project.board.read_bytes() == change.data
    assert project.schematic.read_bytes() != before[0]
    assert len(edit_ids(tmp_path / "p")) == 1
