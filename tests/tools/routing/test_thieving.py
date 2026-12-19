# SPDX-License-Identifier: Apache-2.0
"""add_copper_thieving (SC-INV-RTE-015)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.formats import inspect_file
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build
from tests.helpers import Tools

from .boards import Maker, f_r2, keepout
from .kicad import drc
from .test_tracks import Scenario

#: A rule area that forbids copper on F.Cu only.
AREA = ((30, 25), (45, 25), (45, 35), (30, 35))


def board_with_area(major: int = 10) -> Maker:
    made = f_r2(major)
    area = keepout(*AREA, tracks=True, vias=True, pads=True, copperpour=True)
    old = area.find("layers")
    assert old is not None
    area.replace(old, build("layers", "F.Cu"))
    made.board.add(area)
    made.track("N1", (9.225, 30), (9.225, 33))
    made.track("N1", (9.225, 33), (13.225, 33))
    made.track("N1", (13.225, 33), (13.225, 30))
    return made


async def thieve(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("add_copper_thieving", board=str(board), **args)


async def apply(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    plan = await thieve(tools, board, **args)
    return await thieve(
        tools, board, dry_run=False, expected_plan_revision=plan["plan_revision"], **args
    )


def circles(text: str) -> list[tuple[str, float, float]]:
    found = re.findall(
        r"\(gr_circle\s+\(center ([-\d.]+) ([-\d.]+)\).*?\(layer \"([^\"]+)\"\)", text, re.S
    )
    return [(layer, float(x), float(y)) for x, y, layer in found]


def in_area(x: float, y: float) -> bool:
    return 30 - 0.5 <= x <= 45 + 0.5 and 25 - 0.5 <= y <= 35 + 0.5


async def test_sc_inv_rte_015_dots(tools: Tools, tmp_path: Path) -> None:
    board = board_with_area().write(tmp_path)
    args = {"layers": ["F.Cu", "B.Cu"], "pitch": 2, "element_size": 1, "clearance": 1}
    body = await thieve(tools, board, **args)
    front, back = body["plan"]
    assert (front["layer"], back["layer"]) == ("F.Cu", "B.Cu")
    for row in body["plan"]:
        assert row["element_count"] > 0
        assert row["area_fraction_after"] > row["area_fraction_before"]
        assert row["copper_area_added"] == pytest.approx(
            row["element_count"] * math.pi * 0.25, rel=0.01
        )
    assert front["element_count"] < back["element_count"]
    assert body["changed"] is False
    assert body["group_uuid"] is None
    done = await thieve(
        tools, board, dry_run=False, expected_plan_revision=body["plan_revision"], **args
    )
    assert done["changed"] is True
    assert done["group_uuid"]
    text = board.read_text()
    placed = circles(text)
    assert len(placed) == front["element_count"] + back["element_count"]
    assert not any(in_area(x, y) for layer, x, y in placed if layer == "F.Cu")
    assert any(in_area(x, y) for layer, x, y in placed if layer == "B.Cu")
    # Clear of the board edge (0..50, 0..40) by edge_clearance plus the radius.
    assert all(1.5 <= x <= 48.5 and 1.5 <= y <= 38.5 for _, x, y in placed)
    blocks = re.findall(r"\(gr_circle.*?\(uuid", text, re.S)
    assert len(blocks) == len(placed)
    assert not any("(net " in b for b in blocks)
    (group,) = re.findall(r'\(group "thieving".*?\(members ([^)]*)\)', text, re.S)
    assert len(group.split()) == len(placed)


async def test_other_patterns_and_refusals(tools: Tools, tmp_path: Path) -> None:
    board = board_with_area().write(tmp_path)
    error = await tools.fail(
        "add_copper_thieving", board=str(board), layers=["F.Cu"], pitch=0.5, element_size=1
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "pitch")
    error = await tools.fail("add_copper_thieving", board=str(board), layers=["F.SilkS"])
    assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "add_copper_thieving", board=str(board), layers=["B.Cu"], max_elements=5
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "too_many_elements")
    squares = await thieve(tools, board, layers=["B.Cu"], pattern="squares")
    dots = await thieve(tools, board, layers=["B.Cu"])
    (row,) = squares["plan"]
    assert row["element_count"] > 0
    assert row["copper_area_added"] == pytest.approx(row["element_count"], rel=0.01)
    assert row["element_count"] <= dots["plan"][0]["element_count"]
    hatch = await thieve(
        tools, board, layers=["B.Cu"], pattern="crosshatch", pitch=3, element_size=0.3
    )
    assert hatch["plan"][0]["element_count"] > 0
    region = [{"x": 20, "y": 2}, {"x": 30, "y": 2}, {"x": 30, "y": 10}, {"x": 20, "y": 10}]
    small = await thieve(tools, board, layers=["B.Cu"], region=region, stagger=False)
    assert 0 < small["plan"][0]["element_count"] <= 16


async def test_no_outline(tools: Tools, tmp_path: Path) -> None:
    made = Maker(10, ("GND",))
    board = made.write(tmp_path)
    error = await tools.fail("add_copper_thieving", board=str(board), layers=["F.Cu"])
    assert (error["kind"], error["reason"]) == ("plan_blocked", "no_board_outline")


@pytest.mark.kicad
async def test_thieving_passes_drc(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    board = board_with_area(kicad_install.major).write(tmp_path)
    before = await drc(kicad_install, board, tmp_path / "before")
    for pattern in ("dots", "squares", "crosshatch"):
        await apply(tools, board, layers=["F.Cu", "B.Cu"], pattern=pattern, pitch=4)
    after = await drc(kicad_install, board, tmp_path / "after")
    rules = ("clearance", "copper_edge_clearance", "items_not_allowed", "shorting_items")
    assert [v for v in after if v.rule in rules] == [v for v in before if v.rule in rules]


async def live_thieving(tools: Tools, board: Path) -> None:
    if inspect_file(board).major == 9:
        # KiCad 9's API cannot make groups, and the pattern is one.
        args: dict[str, Any] = {"layers": ["B.Cu"], "pitch": 4}
        plan = await thieve(tools, board, **args)
        error = await tools.fail(
            "add_copper_thieving", board=str(board), dry_run=False,
            expected_plan_revision=plan["plan_revision"], **args,
        )  # fmt: skip
        assert error["kind"] == "plan_blocked"
        assert [r["code"] for r in error["reasons"]] == ["api_unrepresentable_item"]
        return
    body = await apply(tools, board, layers=["B.Cu"], pitch=4)
    assert body["source"] == "live"
    assert body["group_uuid"]


LIVE: list[Scenario] = [live_thieving]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
