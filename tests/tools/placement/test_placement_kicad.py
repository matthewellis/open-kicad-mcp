# SPDX-License-Identifier: Apache-2.0
"""The placement tools against what kicad-cli's DRC and a live KiCad say, on 9 and 10."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.placement.parts import Layout, keepouts
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from tests.helpers import Tools

from .boards import (
    Pad,
    Part,
    bga,
    courtyard_ring,
    rectangle,
    rule_area,
    track,
    two,
    via,
    write_board,
)
from .test_placement import basic, positions, stacked

pytestmark = pytest.mark.kicad
FRONT_KEEPOUT = [(8, 8), (32, 8), (32, 12), (8, 12)]


def major(install: SandboxInstall) -> int:
    return int(install.version.split(".")[0])


@pytest.fixture
def cli_tools(kicad_install: SandboxInstall, tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


def names(violation: Any) -> frozenset[str]:
    return frozenset(
        i.description.split()[-1] for i in violation.items if i.description.startswith("Footprint")
    )


COURTYARD_CASES: dict[str, list[Part]] = {
    "touching": [two("R1", 10, 10), two("R2", 13, 10)],
    "five_um": [two("R1", 10, 10), two("R2", 12.995, 10)],
    "eleven_um": [two("R1", 10, 10), two("R2", 12.989, 10)],
    "turned": [
        two("R1", 10, 10, rotation=30),
        two(
            "R2",
            10 + 2.98 * math.cos(math.radians(30)),
            10 - 2.98 * math.sin(math.radians(30)),
            rotation=30,
        ),
        two("R3", 30, 10, rotation=45),
        two("R4", 32.2, 10, rotation=45),
    ],
    "triangles": [
        Part("R1", 10, 10, courtyard=[(0, 0), (4, 0), (0, 4)]),
        Part("R2", 14, 14, courtyard=[(0, 0), (4, 0), (0, 4)], rotation=180),
        Part("R3", 30, 10, courtyard=[(0, 0), (4, 0), (0, 4)]),
        Part("R4", 33, 13, courtyard=[(0, 0), (4, 0), (0, 4)], rotation=180),
    ],
    "ring": [
        Part("U1", 20, 20, courtyard=(10, 10), extra=tuple(courtyard_ring(rectangle(8, 8), "U1h"))),
        two("R1", 20, 20),
        two("R2", 24.5, 20),
    ],
    "sides": [
        two("R1", 10, 10),
        two("R2", 10, 10, back=True),
        two("R3", 20, 10, extra=tuple(courtyard_ring(rectangle(3, 1.5), "R3b", "B.CrtYd"))),
        two("R4", 20, 10, back=True),
    ],
    "open": [
        Part("R1", 10, 10, courtyard=None, extra=tuple(courtyard_ring(rectangle(3, 2), "o")[:3])),
        two("R2", 10, 10),
        two("R3", 20, 10, courtyard=None),
        two("R4", 20, 10.5),
    ],
}


@pytest.mark.parametrize("case", sorted(COURTYARD_CASES))
async def test_courtyards_agree_with_drc(
    case: str, kicad_install: SandboxInstall, tmp_path: Path, tools: Tools, drc: Any
) -> None:
    path = write_board(tmp_path / case, COURTYARD_CASES[case], major=major(kicad_install))
    found = await drc(path)
    kicad = {names(v) for v in found if v.rule == "courtyards_overlap"}
    body = await tools.ok("check_courtyard_overlaps", board=str(path))
    ours = {frozenset((o["a"], o["b"])) for o in body["overlaps"] if o["kicad_reports"]}
    assert ours == kicad
    # Boxes never miss what KiCad reports.
    assert kicad <= {frozenset((o["a"], o["b"])) for o in body["overlaps"]}


@pytest.mark.parametrize("gap", [-0.002, 0.0, 0.004, 0.006, 0.02])
async def test_keepouts_agree_with_drc(
    gap: float, kicad_install: SandboxInstall, tmp_path: Path, drc: Any
) -> None:
    parts = [
        two("R1", 10, 12.75 - gap),
        two("R2", 20, 10, back=True),
        two("R3", 25, 10, courtyard=None),
    ]
    path = write_board(
        tmp_path / "k",
        parts,
        major=major(kicad_install),
        items=[rule_area(FRONT_KEEPOUT, footprints=True)],
    )
    kicad = {n for v in await drc(path) if v.rule == "items_not_allowed" for n in names(v)}
    layout = Layout.read(BoardDoc.parse(path.read_bytes(), file_revision))
    [area] = keepouts(layout.board, "footprints")
    ours = {p.reference for p in layout.parts if area.meets(p)}
    # Without a courtyard, KiCad lets a part into the area; the planners are stricter.
    assert ours - {"R3"} == kicad


async def test_ratsnest_agrees_with_drc(
    kicad_install: SandboxInstall, tmp_path: Path, tools: Tools, drc: Any
) -> None:
    parts = [
        two("R1", 10, 10, "A", "B"),
        two("R2", 20, 10, "A", "B"),
        two("R3", 30, 10, "A", "C"),
        two("R4", 10, 20, "C", "D"),
        two("R5", 20, 20, "C", "D"),
        Part(
            "J1",
            40,
            20,
            (Pad("1", 0, 0, "D", (1.7, 1.7), 1), Pad("2", 0, 2.54, "B", (1.7, 1.7), 1)),
        ),
    ]
    copper = [
        *track("A", (9.2, 10), (9.2, 5), (19.2, 5), (19.2, 10)),
        *track("C", (9.2, 20), (9.2, 25), (15, 25)),
        via("C", 15, 25),
        *track("C", (15, 25), (19.2, 25), (19.2, 20), layer="B.Cu"),
        via("B", 25, 15),
        *track("D", (11, 15), (20, 15)),
        *track("D", (15.5, 12), (15.5, 18)),
    ]
    path = write_board(tmp_path / "r", parts, major=major(kicad_install), items=copper)
    kicad = Counter(
        v.items[0].description.split("[")[1].split("]")[0]
        for v in await drc(path)
        if v.rule == "unconnected_items"
    )
    body = await tools.ok("get_ratsnest", board=str(path), consider_copper=True)
    ours = Counter({n["net"]: n["segment_count"] for n in body["nets"] if n["segment_count"]})
    assert ours == kicad


async def test_scn_sc_plc_003_drc_evidence(
    kicad_install: SandboxInstall, tmp_path: Path, cli_tools: Tools
) -> None:
    turned = basic(
        R1=two("R1", 10, 10, rotation=45),
        R2=two("R2", 12.2, 10, rotation=45),
    )
    path = str(write_board(tmp_path / "t", turned, major=major(kicad_install)))
    body = await cli_tools.ok("score_placement", board=path)
    assert body["drc"]["ran"] is True
    assert body["verdict"] == "pass"
    assert body["courtyard_candidates"][0]["references"] == ["R1", "R2"]
    off = await cli_tools.ok("score_placement", board=path, drc_evidence="off")
    assert off["verdict"] == "hard_fail"
    edge = str(
        write_board(tmp_path / "e", basic(R1=two("R1", 48.8, 10)), major=major(kicad_install))
    )
    body = await cli_tools.ok("score_placement", board=edge)
    assert body["drc"]["ran"]
    assert body["verdict"] == "hard_fail"
    assert body["hard_failures"][0]["evidence"] == "drc"
    clean = str(write_board(tmp_path / "c", basic(), major=major(kicad_install)))
    body = await cli_tools.ok("score_placement", board=clean, drc_evidence="require")
    assert body["drc"]["ran"]
    assert body["verdict"] == "pass"


async def test_plans_pass_drc(
    kicad_install: SandboxInstall, tmp_path: Path, tools: Tools, drc: Any
) -> None:
    area = rule_area([(0, 30), (50, 30), (50, 40), (0, 40)], footprints=True)
    m = major(kicad_install)
    for name, arguments in (
        ("connectivity", {"strategy": "connectivity"}),
        ("grouped", {"strategy": "grouped", "group_by": "nets"}),
    ):
        path = str(write_board(tmp_path / name, stacked(), major=m, items=[area]))
        plan = await tools.ok("plan_placement", board=path, **arguments)
        assert plan["plan_status"] == "applicable", plan["blocking_reasons"]
        await tools.ok(
            "plan_placement",
            board=path,
            **arguments,
            dry_run=False,
            expected_plan_revision=plan["plan_revision"],
        )
        rules = {v.rule for v in await drc(Path(path))}
        assert not rules & {"courtyards_overlap", "items_not_allowed"}, name
    path = str(write_board(tmp_path / "bga", [bga("U1", 25, 20)], major=m))
    plan = await tools.ok("plan_bga_fanout", board=path, reference="U1")
    await tools.ok(
        "plan_bga_fanout",
        board=path,
        reference="U1",
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    found = await drc(Path(path))
    assert not {v.rule for v in found} & {"shorting_items", "tracks_crossing"}
    # The new vias connect: nothing of the inner nets is left unconnected.
    assert not [v for v in found if v.rule == "unconnected_items"]


@asynccontextmanager
async def live_board(
    install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: Path
) -> AsyncIterator[tuple[Tools, Path]]:
    """A sandboxed KiCad of our own with ``path`` open, and tools that reach it."""
    sandbox = KiCadSandbox(install, path)
    try:
        sandbox.start()
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    try:
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        tools = Tools(
            tmp_path,
            kicad_cli=str(install.cli),
            allowed_roots=(tmp_path, sandbox.project_dir),
        )
        from tests.tools.project.test_project_live import until_ready

        await until_ready(tools, sandbox.board)
        yield tools, sandbox.board
    finally:
        sandbox.stop()


@pytest.fixture
async def live(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Tools, Path]]:
    path = write_board(tmp_path / "live", basic(), major=major(kicad_install))
    async with live_board(kicad_install, tmp_path, monkeypatch, path) as found:
        yield found


async def test_scn_sc_plc_012_and_023_live(live: tuple[Tools, Path]) -> None:
    tools, board = live
    saved = board.read_bytes()
    await tools.ok("move_footprint", board=str(board), reference="R1", x=12, y=12)
    body = await tools.ok("score_placement", board=str(board), drc_evidence="off")
    assert body["source"] == "live"
    found = await tools.ok("check_courtyard_overlaps", board=str(board), references=["R1"])
    assert found["source"] == "live"
    saved_view = await tools.ok("get_ratsnest", board=str(board), board_source="saved")
    assert saved_view["source"] == "saved_file"
    args = {"ic_reference": "U1", "capacitor_references": ["C2"]}
    plan = await tools.ok("place_decoupling_caps", board=str(board), **args)
    done = await tools.ok(
        "place_decoupling_caps",
        board=str(board),
        **args,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (done["source"], done["undo"], done["score_after"]) == ("live", {"steps": 1}, 100)
    assert board.read_bytes() == saved
    listed = await tools.ok("find_footprint", board=str(board), reference="C2")
    assert (listed["matches"][0]["x"], listed["matches"][0]["y"]) == (25.0, 23.95)
    assert positions(str(board))["C2"][:2] == (45.0, 35.0)
