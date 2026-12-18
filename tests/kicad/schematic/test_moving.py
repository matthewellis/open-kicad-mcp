# SPDX-License-Identifier: Apache-2.0
"""Moving and turning symbols with their wiring, also checked by KiCad (A-SCH-14, A-SCH-15)."""

from __future__ import annotations

import random
from collections.abc import Iterable
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import DesignTrace, read_symbols, walk_hierarchy
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, SheetResult, edit_schematic
from open_kicad_mcp.kicad.schematic.moving import Moved, Pose, move_symbols, travelling
from open_kicad_mcp.kicad.schematic.symbols import Point
from tests.kicad.board_fakes import context
from tests.tools.schematic.builder import Design

from .oracle import kicad_nets, random_sheet, traced_nets

STEP = 12_700


async def shift(
    path: Path,
    references: Iterable[str],
    by: Point = (0, 0),
    *,
    turn: int = 0,
    mirror: str | None = None,
    drag: bool = True,
    straighten: bool = True,
    group: bool = False,
) -> SheetResult[Moved]:
    wanted = set(references)

    def plan(edit: SheetEdit) -> Moved:
        poses = {
            s.uuid: Pose(
                (s.at[0] + by[0], s.at[1] + by[1]), (s.rotation + turn) % 360, mirror or s.mirror
            )
            for s in edit.before.symbols
            if s.stored_reference in wanted
        }
        rigid = travelling(edit.before, poses) if group else ()
        return move_symbols(edit, poses, drag=drag, straighten=straighten, rigid=rigid, offset=by)

    return await edit_schematic(context(path.parent), str(path), plan)


def partition(path: Path) -> set[frozenset[tuple[str, str]]]:
    return set(traced_nets(DesignTrace(walk_hierarchy(path))))


def wires(result: SheetResult[Moved]) -> set[tuple[tuple[float, float], ...]]:
    found: set[tuple[tuple[float, float], ...]] = set()
    for wire in result.root.find_all("wire"):
        pts = wire.find("pts")
        assert pts is not None
        points = [(p.get_float(0) or 0, p.get_float(1) or 0) for p in pts.find_all("xy")]
        found.add(tuple(sorted(points)))
    return found


async def test_bends_follow(tmp_path: Path) -> None:
    design = Design(tmp_path)
    sheet = design.root
    sheet.symbol("R", "R1", (50.8, 50.8))
    sheet.symbol("R", "R2", (76.2, 76.2))
    sheet.wire((50.8, 54.61), (50.8, 72.39))
    sheet.wire((50.8, 72.39), (76.2, 72.39))
    path = design.write()
    before = partition(path)
    result = await shift(path, ["R1"], (8 * STEP, -2 * STEP))
    assert wires(result) == {
        ((60.96, 52.07), (60.96, 72.39)),
        ((60.96, 72.39), (76.2, 72.39)),
    }
    assert (result.value.wires_straightened, result.value.left_diagonal) == (1, [])
    assert partition(path) == before


async def test_bridge_and_detach(tmp_path: Path) -> None:
    design = Design(tmp_path)
    sheet = design.root
    sheet.symbol("R", "R1", (50.8, 50.8))
    sheet.symbol("R", "R2", (50.8, 58.42))
    sheet.no_connect((50.8, 46.99))
    sheet.label("X", (50.8, 62.23))
    path = design.write()
    original = path.read_bytes()
    before = partition(path)
    result = await shift(path, ["R1"], (4 * STEP, 0))
    assert wires(result) == {((50.8, 54.61), (55.88, 54.61))}
    assert result.value.flags_moved[0][1:] == ((508_000, 469_900), (558_800, 469_900))
    assert partition(path) == before
    path.write_bytes(original)
    result = await shift(path, ["R2"], (4 * STEP, 0), drag=False)
    assert wires(result) == set()
    assert [(kind, at) for kind, _, at in result.value.detached] == [("label", (508_000, 622_300))]


async def test_landing_on_another_net_is_refused(tmp_path: Path) -> None:
    design = Design(tmp_path)
    sheet = design.root
    sheet.symbol("R", "R1", (50.8, 50.8))
    sheet.label("A", (50.8, 46.99))
    sheet.wire((60.96, 46.99), (60.96, 40.64))
    sheet.label("B", (60.96, 40.64))
    path = design.write()
    saved = path.read_bytes()
    with pytest.raises(OkmError) as caught:
        await shift(path, ["R1"], (8 * STEP, 0))
    assert caught.value.kind is ErrorKind.PLAN_BLOCKED
    assert caught.value.fields["reasons"][0]["code"] == "net_merge"
    assert caught.value.fields["reasons"][0]["nets"] == ["A", "B"]
    assert path.read_bytes() == saved


async def test_group_keeps_its_wiring(tmp_path: Path) -> None:
    design = Design(tmp_path)
    sheet = design.root
    sheet.symbol("R", "R1", (50.8, 50.8))
    sheet.symbol("R", "R2", (63.5, 50.8))
    sheet.symbol("R", "R3", (88.9, 63.5))
    sheet.wire((50.8, 46.99), (50.8, 40.64))
    sheet.wire((50.8, 40.64), (63.5, 40.64))
    sheet.wire((63.5, 40.64), (63.5, 46.99))
    sheet.label("TOP", (55.88, 40.64))
    sheet.wire((63.5, 54.61), (63.5, 59.69))
    sheet.wire((63.5, 59.69), (88.9, 59.69))
    path = design.write()
    before = partition(path)
    result = await shift(path, ["R1", "R2"], (2 * STEP, 0), group=True)
    assert wires(result) == {
        ((53.34, 40.64), (53.34, 46.99)),
        ((53.34, 40.64), (66.04, 40.64)),
        ((66.04, 40.64), (66.04, 46.99)),
        ((66.04, 54.61), (66.04, 59.69)),
        ((66.04, 59.69), (88.9, 59.69)),
    }
    assert partition(path) == before


async def test_fields_turn_with_the_body(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    path = design.write()
    path.write_text(
        path.read_text().replace('"R1"\n\t\t\t(at 50.8 50.8 0)', '"R1"\n\t\t\t(at 53.34 50.8 0)')
    )
    result = await shift(path, ["R1"], turn=90)

    def spot(root: object) -> tuple[float | None, ...]:
        at = next(result.root.find_all("symbol")).find("property")
        assert at is not None
        found = at.find("at")
        assert found is not None
        return tuple(found.get_float(i) for i in range(3))

    assert spot(result) == (50.8, 48.26, 0)
    for turn, mirror in ((0, "x"), (180, "y"), (270, None)):
        result = await shift(path, ["R1"], turn=turn, mirror=mirror)
    at = spot(result)
    # R1 is now at 180 degrees with mirror y, so the field is on its old side again.
    assert next(result.root.find_all("symbol")).value_of("mirror") == "y"
    assert at[1] == 50.8


def connected(nets: set[frozenset[tuple[str, str]]]) -> set[frozenset[tuple[str, str]]]:
    return {n for n in nets if len(n) > 1}


async def try_moves(path: Path, seed: int) -> int:
    """Move parts of a crowded sheet about; returns how many moves were possible."""
    rnd = random.Random(seed)
    done = 0
    for _ in range(12):
        known = sorted({s.stored_reference for s in read_symbols(walk_hierarchy(path).root.root)})
        chosen = rnd.sample(known, rnd.choice((1, 1, 2, 3)))
        by = (rnd.randrange(-6, 7) * STEP, rnd.randrange(-6, 7) * STEP)
        before, saved = partition(path), path.read_bytes()
        turn = rnd.choice((0, 0, 90, 180, 270)) if len(chosen) == 1 else 0
        try:
            await shift(
                path,
                chosen,
                by if not turn else (0, 0),
                turn=turn,
                straighten=rnd.random() < 0.8,
                group=len(chosen) > 1,
            )
        except OkmError as exc:
            # A random move may be refused; that is one allowed outcome, not the expected one.
            assert exc.kind is ErrorKind.PLAN_BLOCKED  # noqa: PT017
            assert path.read_bytes() == saved
            continue
        done += 1
        # A moved pin may land on something without a name, so nets can grow but never part.
        after = partition(path)
        assert all(any(net <= new for new in after) for net in before)
    return done


async def test_random_moves_keep_every_net(tmp_path: Path) -> None:
    done = 0
    for seed in range(12):
        path = random_sheet(tmp_path / str(seed), seed, 10).write()
        done += await try_moves(path, seed)
    assert done > 30


@pytest.mark.kicad
async def test_kicad_sees_the_same_nets_after_moves(
    runner: CliRunner, major: int, tmp_path: Path
) -> None:
    for seed in range(100, 106):
        path = random_sheet(tmp_path / str(seed), seed, major).write()
        before = kicad_nets(await export_netlist(runner, path))
        assert await try_moves(path, seed)
        after = kicad_nets(await export_netlist(runner, path))
        assert all(any(net <= new for new in after) for net in before)
        assert traced_nets(DesignTrace(walk_hierarchy(path))) == after
