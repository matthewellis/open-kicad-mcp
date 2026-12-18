# SPDX-License-Identifier: Apache-2.0
"""reannotate_board on closed files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.safety import edit_ids
from open_kicad_mcp.kicad.sexpr import parse
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


@pytest.fixture(params=[9, 10])
def project(request: pytest.FixtureRequest, tmp_path: Path) -> FixtureProject:
    return write_divider_project(tmp_path / "p", major=request.param)


def board_references(project: FixtureProject) -> dict[str, str]:
    """Footprint uuid to reference."""
    root = parse(project.board.read_bytes()).root
    found: dict[str, str] = {}
    for footprint in root.find_all("footprint"):
        field = next(p for p in footprint.find_all("property") if p.get(0) == "Reference")
        found[footprint.value_of("path") or ""] = field.get(1) or ""
    return found


def sheet_references(project: FixtureProject) -> dict[str, str]:
    """Footprint path (``/<symbol uuid>``) to the instance reference."""
    root = parse(project.schematic.read_bytes()).root
    found: dict[str, str] = {}
    for symbol in root.find_all("symbol"):
        for path in symbol.walk():
            if path.head == "path" and path.value_of("reference"):
                found[f"/{symbol.value_of('uuid')}"] = path.value_of("reference") or ""
    return found


async def plan_and_apply(tools: Tools, **arguments: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    plan = await tools.ok("reannotate_board", **arguments)
    assert plan["dry_run"] is True
    assert plan["changed"] is False
    done = await tools.ok(
        "reannotate_board", **arguments, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    return plan, done


async def test_scn_inv_pcb_032_swap_on_board_and_schematic(
    tools: Tools, project: FixtureProject
) -> None:
    before_board, before_sheet = board_references(project), sheet_references(project)
    assert before_board == before_sheet
    folder = project.board.parent
    undo_before = len(edit_ids(folder))
    plan, done = await plan_and_apply(
        tools, board=str(project.board), direction="bottom_to_top_left_to_right"
    )
    renames = {(r["from"], r["to"]) for r in plan["plan"]["renames"]}
    assert renames == {("R1", "R2"), ("R2", "R1")}
    assert {(c["from"], c["to"]) for c in plan["plan"]["schematic_changes"]} == renames
    assert done["changed"] is True
    assert done["source"] == "file"
    assert sorted(done["updated_files"]) == sorted([str(project.schematic), str(project.board)])
    after_board = board_references(project)
    assert after_board == sheet_references(project)
    swapped = {"R1": "R2", "R2": "R1", "J1": "J1"}
    assert after_board == {path: swapped[ref] for path, ref in before_board.items()}
    assert len(edit_ids(folder)) == undo_before + 1  # one undo step for both files
    again = await tools.ok(
        "reannotate_board", board=str(project.board), direction="bottom_to_top_left_to_right"
    )
    assert again["plan"]["renames"] == []


async def test_back_prefix_and_exclusions(tools: Tools, project: FixtureProject) -> None:
    plan = await tools.ok(
        "reannotate_board",
        board=str(project.board),
        front_prefix="F",
        exclude_prefixes=["J"],
        front_start=10,
    )
    assert {(r["from"], r["to"]) for r in plan["plan"]["renames"]} == {
        ("R1", "FR10"),
        ("R2", "FR11"),
    }
    assert plan["plan"]["excluded"] == ["J1"]


async def test_refusals_leave_both_files(tools: Tools, project: FixtureProject) -> None:
    files = [project.board, project.schematic]
    before = [p.read_bytes() for p in files]
    board = str(project.board)
    arguments = {"board": board, "direction": "bottom_to_top_left_to_right"}
    error = await tools.fail("reannotate_board", **arguments, dry_run=False)
    assert error["reason"] == "plan_revision_required"
    plan = await tools.ok("reannotate_board", **arguments)
    project.schematic.write_bytes(project.schematic.read_bytes() + b"\n")
    before[1] = project.schematic.read_bytes()
    error = await tools.fail(
        "reannotate_board", **arguments, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    assert error["kind"] == "stale_target"
    # The schematic says R7 where the board says R1.
    project.schematic.write_bytes(project.schematic.read_bytes().replace(b'"R1"', b'"R7"'))
    before[1] = project.schematic.read_bytes()
    error = await tools.fail("reannotate_board", **arguments)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "board_schematic_out_of_sync")
    assert [p.read_bytes() for p in files] == before


async def test_board_only(tools: Tools, project: FixtureProject) -> None:
    sheet = project.schematic.read_bytes()
    _, done = await plan_and_apply(
        tools, board=str(project.board), board_only=True, direction="bottom_to_top_left_to_right"
    )
    assert done["updated_files"] == [str(project.board)]
    assert "schematic_out_of_sync" in [w["code"] for w in done["warnings"]]
    assert project.schematic.read_bytes() == sheet


# The live route, with KiCad's answers faked -------------------------------------------------------


def _live_plan(project: FixtureProject) -> Any:
    from open_kicad_mcp.kicad.board.model import BoardDoc
    from open_kicad_mcp.kicad.board.reannotate import Options, plan_of
    from open_kicad_mcp.kicad.schematic.hierarchy import find_hierarchy

    board = BoardDoc.parse(project.board.read_bytes(), lambda d: "r1:x")
    hierarchy = find_hierarchy(project.schematic)
    return plan_of(board, hierarchy, Options(direction="bottom_to_top_left_to_right"))


@pytest.mark.parametrize("outcome", ["refused", "sheet_changed_meanwhile", "unknown"])
async def test_live_failure_and_the_schematic(
    project: FixtureProject, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from types import SimpleNamespace

    from open_kicad_mcp.errors import ErrorKind, OkmError
    from open_kicad_mcp.kicad.board import reannotate
    from tests.kicad.board_fakes import context

    async def live_route(ipc: Any, path: Path) -> Any:
        return SimpleNamespace(refusal=None, write="live", fallback=None)

    async def failing(*args: Any, **kwargs: Any) -> Any:
        if outcome == "sheet_changed_meanwhile":
            meanwhile.append(project.schematic.read_bytes() + b"\n")
            project.schematic.write_bytes(meanwhile[0])
        kind = ErrorKind.OUTCOME_UNCERTAIN if outcome == "unknown" else ErrorKind.CONFLICT
        raise OkmError(kind, "KiCad said no.")

    meanwhile: list[bytes] = []
    monkeypatch.setattr(reannotate, "route_board", live_route)
    monkeypatch.setattr(reannotate, "edit_board", failing)
    original = project.schematic.read_bytes()
    plan = _live_plan(project)
    ctx = context(project.board.parent)
    with pytest.raises(OkmError) as caught:
        await reannotate.apply(ctx, project.board, plan, "reannotate_board", None)
    error = caught.value
    if outcome == "refused":
        assert error.kind is ErrorKind.CONFLICT
        assert error.fields["restored"] == [str(project.schematic)]
        assert project.schematic.read_bytes() == original
    elif outcome == "sheet_changed_meanwhile":
        assert (error.kind, error.reason) == (ErrorKind.OUTCOME_UNCERTAIN, "schematic_not_restored")
        assert error.fields["not_restored"] == [str(project.schematic)]
        assert error.fields["restored"] == []
        assert project.schematic.read_bytes() == meanwhile[0]  # someone else's save is kept
    else:
        assert (error.kind, error.reason) == (ErrorKind.OUTCOME_UNCERTAIN, "board_outcome_unknown")
        assert error.fields["written_sheets"] == [str(project.schematic)]
        assert project.schematic.read_bytes() != original  # left as the board may now be


async def test_scn_inv_pcb_033_refused_while_the_schematic_is_open(
    tools: Tools, project: FixtureProject
) -> None:
    from open_kicad_mcp.kicad.safety import kicad_lock_path

    arguments = {"board": str(project.board), "direction": "bottom_to_top_left_to_right"}
    plan = await tools.ok("reannotate_board", **arguments)  # a dry run reads only
    kicad_lock_path(project.schematic).write_text("{}")
    files = [project.board, project.schematic]
    before = [p.read_bytes() for p in files]
    error = await tools.fail(
        "reannotate_board", **arguments, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert error["path"] == str(project.schematic)
    assert "Close" in error["hint"]
    assert [p.read_bytes() for p in files] == before
