# SPDX-License-Identifier: Apache-2.0
"""solve_copper_current: analytic boards, the two solvers against each other, and errors."""

from __future__ import annotations

import math
import shutil
import struct
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import copper_current as cc
from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access, read_board
from open_kicad_mcp.kicad.board.stackup import add_default_stackup
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, sym
from open_kicad_mcp.server import ToolContext
from tests.helpers import Tools

from ..export_manufacturing.conftest import private_tools
from .boards import Maker, f_r2
from .test_zones import pour

pytestmark = pytest.mark.skipif(not cc.HAVE_SCIPY, reason="needs the solver extra")

RHO = 1.72e-8
#: Sheet resistance of 35 µm copper, ohm per square.
SHEET_35 = RHO / 35e-6
Box = tuple[float, float, float, float]


def rect(x1: float, y1: float, x2: float, y2: float) -> list[tuple[float, float]]:
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def zone(made: Maker, net: str, layer: str, *fills: list[tuple[float, float]]) -> str:
    outline = fills[0] if fills else rect(0, 0, 1, 1)
    return made.add(
        "zone",
        build("layer", layer),
        build("hatch", sym("edge"), 0.5),
        build("connect_pads", build("clearance", 0)),
        build("min_thickness", 0.25),
        build("fill", sym("yes"), build("thermal_gap", 0.5), build("thermal_bridge_width", 0.5)),
        build("polygon", build("pts", *(build("xy", x, y) for x, y in outline))),
        *(
            build(
                "filled_polygon",
                build("layer", layer),
                build("pts", *(build("xy", x, y) for x, y in f)),
            )
            for f in fills
        ),
        net=net,
    )


def strip_board(
    tmp: Path,
    *,
    layers: tuple[str, ...] = ("F.Cu",),
    through: bool = False,
    fill: list[tuple[float, float]] | None = None,
    copper: int = 2,
) -> Path:
    """A 30 x 2 mm strip of net P from x 5 to 35, with 2 x 2 mm pads A1.1 and B1.1 at its ends."""
    made = Maker(10, ("P", "Q"), copper)
    made.outline(0, 0, 40, 22)
    kind = "thru_hole" if through else "smd"
    for ref, x in (("A1", 6), ("B1", 34)):
        made.footprint(ref, x, 11, [made.pad("1", 0, 0, 2, 2, "P", kind=kind)])
    made.footprint("C1", 20, 18, [made.pad("1", 0, 0, 1, 1, "Q")])
    for layer in layers:
        zone(made, "P", layer, fill or rect(5, 10, 35, 12))
    return made.write(tmp, "strip")


def call(**extra: Any) -> dict[str, Any]:
    return {"paths": [{"net": "P", "source": "A1.1", "sink": "B1.1"}], **extra}


def strip_mohm(length_mm: float, width_mm: float, sheet: float = SHEET_35) -> float:
    return sheet * length_mm / width_mm * 1e3


async def test_single_strip_matches_rho_l_over_wt(tmp_path: Path) -> None:
    board = strip_board(tmp_path)
    before = board.read_bytes()
    body = await Tools(tmp_path).ok("solve_copper_current", board=str(board), **call())
    path = body["paths"][0]
    # The pads are equipotential; current crosses the 26 mm of strip between their inner edges.
    assert path["resistance_mohm"] == pytest.approx(strip_mohm(26, 2), rel=0.01)
    assert path["status"] == "solved"
    assert path["share"]["F.Cu"] == pytest.approx(1.0)
    assert path["power_w"] == pytest.approx(30**2 * path["resistance_mohm"] / 1e3, rel=1e-3)
    assert path["voltage_drop_mv"] == pytest.approx(30 * path["resistance_mohm"], rel=1e-3)
    front = next(p for p in path["peaks"] if p["layer"] == "F.Cu")
    # 30 A over 2 mm of width.
    assert front["a_per_mm"] == pytest.approx(15, rel=0.03)
    assert front["a_per_mm2"] == pytest.approx(15 / 0.035, rel=0.03)
    assert body["outcome"] == {"status": "complete", "requested": 1, "completed": 1}
    assert body["solver"] == "scipy"
    assert body["fills"] == "stored"
    codes = {w["code"] for w in body["warnings"]}
    assert {"copper_thickness_default", "dielectric_default", "fills_as_stored"} <= codes
    assert board.read_bytes() == before


async def test_two_layers_in_parallel_halve_the_resistance(tmp_path: Path) -> None:
    one = strip_board(tmp_path / "one", through=True)
    two = strip_board(tmp_path / "two", through=True, layers=("F.Cu", "B.Cu"))
    single = await Tools(tmp_path).ok("solve_copper_current", board=str(one), **call())
    double = await Tools(tmp_path).ok("solve_copper_current", board=str(two), **call())
    r1 = single["paths"][0]["resistance_mohm"]
    r2 = double["paths"][0]["resistance_mohm"]
    assert r2 == pytest.approx(r1 / 2, rel=0.01)
    assert double["paths"][0]["share"] == pytest.approx({"F.Cu": 0.5, "B.Cu": 0.5}, abs=0.01)


async def test_a_neck_holds_the_peak(tmp_path: Path) -> None:
    neck = [(5, 10), (19, 10), (19, 10.75), (21, 10.75), (21, 10), (35, 10)]
    neck += [(35, 12), (21, 12), (21, 11.25), (19, 11.25), (19, 12), (5, 12)]
    board = strip_board(tmp_path, fill=neck)
    body = await Tools(tmp_path).ok("solve_copper_current", board=str(board), **call())
    front = next(p for p in body["paths"][0]["peaks"] if p["layer"] == "F.Cu")
    assert 18.8 <= front["x"] <= 21.2
    assert 10.7 <= front["y"] <= 11.3
    # 30 A through 0.5 mm, more at the corners where the current turns in.
    assert front["a_per_mm"] >= 55
    wide = strip_mohm(24, 2) + strip_mohm(2, 0.5)
    assert body["paths"][0]["resistance_mohm"] == pytest.approx(wide, rel=0.08)


async def test_vias_join_layers_as_plated_barrels(tmp_path: Path) -> None:
    made = Maker(10, ("P",))
    made.outline(0, 0, 40, 22)
    for ref, x in (("A1", 6), ("B1", 34)):
        made.footprint(ref, x, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    zone(made, "P", "F.Cu", rect(5, 10, 12, 12))
    zone(made, "P", "F.Cu", rect(28, 10, 35, 12))
    zone(made, "P", "B.Cu", rect(10, 10, 30, 12))
    tools = Tools(tmp_path)
    board = made.write(tmp_path / "none", "vias")
    error = await tools.fail("solve_copper_current", board=str(board), **call())
    assert error["reason"] == "not_connected"
    made.via("P", 11, 11)
    made.via("P", 29, 11)
    board = made.write(tmp_path / "two", "vias")
    body = await tools.ok("solve_copper_current", board=str(board), **call(dielectric_mm=[1.53]))
    path = body["paths"][0]
    assert path["vias"] == 2
    barrel = RHO * 1.53e-3 / (math.pi * 0.3e-3 * 20e-6) * 1e3
    # 8 mm of front strip, 18 mm of back strip and two barrels, plus spreading at each via.
    expected = strip_mohm(8, 2) + strip_mohm(18, 2) + 2 * barrel
    assert expected < path["resistance_mohm"] < expected * 1.25
    thicker = await tools.ok(
        "solve_copper_current", board=str(board), **call(dielectric_mm=[1.53], via_plating_um=40)
    )
    assert thicker["paths"][0]["resistance_mohm"] < path["resistance_mohm"] - barrel * 0.9


async def test_copper_from_arguments_and_stackup(tmp_path: Path) -> None:
    made = Maker(10, ("P",), copper=4)
    add_default_stackup(made.root)
    made.footprint("A1", 6, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    made.footprint("B1", 34, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    zone(made, "P", "F.Cu", rect(5, 10, 35, 12))
    board = made.write(tmp_path, "four")
    tools = Tools(tmp_path)
    body = await tools.ok("solve_copper_current", board=str(board), **call())
    assert {layer["source"] for layer in body["stack"]["layers"]} == {"stackup"}
    assert body["stack"]["dielectric_source"] == "stackup"
    assert len(body["stack"]["dielectric_mm"]) == 3
    doubled = await tools.ok(
        "solve_copper_current", board=str(board), **call(copper_um={"F.Cu": 70})
    )
    front = next(layer for layer in doubled["stack"]["layers"] if layer["name"] == "F.Cu")
    assert front == {"name": "F.Cu", "copper_um": 70, "source": "argument"}
    ratio = body["paths"][0]["resistance_mohm"] / doubled["paths"][0]["resistance_mohm"]
    assert ratio == pytest.approx(70 / body["stack"]["layers"][0]["copper_um"], rel=1e-6)
    error = await tools.fail("solve_copper_current", board=str(board), **call(dielectric_mm=[1]))
    assert (error["field"], error["reason"]) == ("dielectric_mm", "wrong_count")
    error = await tools.fail("solve_copper_current", board=str(board), **call(copper_um={"X": 1}))
    assert error["reason"] == "not_copper"


async def test_tracks_carry_current_only_when_asked(tmp_path: Path) -> None:
    made = Maker(10, ("P",))
    for ref, x in (("A1", 6), ("B1", 34)):
        made.footprint(ref, x, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    made.track("P", (6, 11), (34, 11), width=1.0)
    board = made.write(tmp_path, "track")
    tools = Tools(tmp_path)
    error = await tools.fail("solve_copper_current", board=str(board), **call())
    assert error["reason"] == "no_zone_fill"
    body = await tools.ok("solve_copper_current", board=str(board), **call(include_tracks=True))
    assert body["paths"][0]["resistance_mohm"] == pytest.approx(strip_mohm(26, 1), rel=0.03)


async def test_errors_name_the_path(tmp_path: Path) -> None:
    board = strip_board(tmp_path)
    tools = Tools(tmp_path)

    async def fail(**path: Any) -> dict[str, Any]:
        args = {"net": "P", "source": "A1.1", "sink": "B1.1", **path}
        return await tools.fail("solve_copper_current", board=str(board), paths=[args])

    error = await fail(net="NOPE")
    assert (error["kind"], error["field"]) == ("not_found", "paths[0].net")
    error = await fail(net="/P")
    assert error["candidates"] == ["P"]
    assert "Did you mean P" in error["hint"]
    error = await fail(source="A1.9")
    assert (error["kind"], error["what"], error["candidates"]) == ("not_found", "pad", ["A1.1"])
    error = await fail(sink="C1.1")
    assert (error["reason"], error["pad_nets"], error["field"]) == (
        "pad_not_on_net",
        ["Q"],
        "paths[0].sink",
    )
    error = await fail(sink="A1.1")
    assert error["reason"] == "same_pad"
    error = await fail(source="A1")
    assert error["kind"] == "invalid_argument"
    error = await fail(grid_mm=0.01)
    assert error["kind"] == "invalid_argument"


async def test_pad_outside_the_fill(tmp_path: Path) -> None:
    made = Maker(10, ("P",))
    made.footprint("A1", 6, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    made.footprint("B1", 60, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    zone(made, "P", "F.Cu", rect(5, 10, 35, 12))
    board = made.write(tmp_path, "far")
    error = await Tools(tmp_path).fail("solve_copper_current", board=str(board), **call())
    assert (error["reason"], error["pads"]) == ("pad_outside_copper", ["B1.1"])


async def test_unfilled_zones_are_reported(tmp_path: Path) -> None:
    made = Maker(10, ("P",))
    for ref, x in (("A1", 6), ("B1", 34)):
        made.footprint(ref, x, 11, [made.pad("1", 0, 0, 2, 2, "P")])
    zone(made, "P", "F.Cu", rect(5, 10, 35, 12))
    zone(made, "P", "B.Cu")
    board = made.write(tmp_path, "half")
    body = await Tools(tmp_path).ok("solve_copper_current", board=str(board), **call())
    warning = next(w for w in body["warnings"] if w["code"] == "zones_not_filled")
    assert "P on B.Cu" in warning["message"]


async def test_heatmap_is_written_only_where_asked(tmp_path: Path) -> None:
    board = strip_board(tmp_path)
    tools = Tools(tmp_path)
    out = tmp_path / "maps" / "strip.png"
    heat = {"layer": "F.Cu", "output": str(out), "region": {"x1": 4, "y1": 9, "x2": 20, "y2": 13}}
    body = await tools.ok("solve_copper_current", board=str(board), **call(heatmap=heat))
    data = out.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    assert width > 100
    assert height > 40
    assert body["heatmap"]["output"] == str(out)
    assert body["heatmap"]["max_a_per_mm"] == pytest.approx(15, rel=0.03)
    shown = body["heatmap"]["region"]
    assert shown["x1"] == pytest.approx(4, abs=0.11)
    assert shown["x2"] == pytest.approx(20, abs=0.11)
    error = await tools.fail(
        "solve_copper_current",
        board=str(board),
        **call(heatmap={**heat, "output": str(tmp_path / "a.jpg")}),
    )
    assert (error["field"], error["reason"]) == ("heatmap.output", "extension")
    error = await tools.fail(
        "solve_copper_current", board=str(board), **call(heatmap={**heat, "layer": "In1.Cu"})
    )
    assert error["reason"] == "not_copper"
    error = await tools.fail(
        "solve_copper_current", board=str(board), **call(heatmap={**heat, "output": str(board)})
    )
    assert error["reason"] in ("output_is_design_file", "extension")


async def test_a_timeout_gives_a_partial_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = strip_board(tmp_path)
    solved = cc.solve
    calls = []

    def slow(mesh: cc.Mesh, source: str, sink: str, *, deadline: float | None = None) -> Any:
        calls.append(source)
        if len(calls) > 1:
            raise cc.SolveTimeoutError
        return solved(mesh, source, sink, deadline=deadline)

    monkeypatch.setattr(cc, "solve", slow)
    path = {"net": "P", "source": "A1.1", "sink": "B1.1"}
    body = await Tools(tmp_path).ok(
        "solve_copper_current", board=str(board), paths=[path, path, path]
    )
    assert [p["status"] for p in body["paths"]] == ["solved", "timed_out", "skipped"]
    assert body["outcome"] == {"status": "partial", "requested": 3, "completed": 1}
    assert "timed_out" in {w["code"] for w in body["warnings"]}


async def test_without_scipy_the_python_solver_agrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    neck = [(5, 10), (19, 10), (19, 10.75), (21, 10.75), (21, 10), (35, 10)]
    neck += [(35, 12), (21, 12), (21, 11.25), (19, 11.25), (19, 12), (5, 12)]
    board = strip_board(tmp_path, fill=neck, through=True, layers=("F.Cu", "B.Cu"))
    args = call(paths=[{"net": "P", "source": "A1.1", "sink": "B1.1", "grid_mm": 0.2}])
    fast = await Tools(tmp_path).ok("solve_copper_current", board=str(board), **args)
    monkeypatch.setattr(cc, "HAVE_SCIPY", False)
    slow = await Tools(tmp_path).ok("solve_copper_current", board=str(board), **args)
    assert slow["solver"] == "python"
    assert "solver_slow" in {w["code"] for w in slow["warnings"]}
    a, b = fast["paths"][0], slow["paths"][0]
    assert b["solver"] == "python_cg"
    assert b["iterations"] > 0
    assert b["resistance_mohm"] == pytest.approx(a["resistance_mohm"], rel=1e-5)
    assert (b["cells"], b["nodes"]) == (a["cells"], a["nodes"])
    for p, q in zip(a["peaks"], b["peaks"], strict=True):
        assert q["a_per_mm"] == pytest.approx(p["a_per_mm"], rel=1e-4)
        # The neck is symmetric, so equal peaks at its two ends may be picked either way.
        assert (q["x"] is None) == (p["x"] is None)
        if p["x"] is not None:
            assert 18.5 <= q["x"] <= 21.5
            assert 18.5 <= p["x"] <= 21.5
    assert b["share"] == pytest.approx(a["share"], abs=1e-4)


# The solver module on its own ----------------------------------------------------------------


def _strip_copper() -> tuple[cc.NetCopper, cc.Stack]:
    pads = [
        cc.Pad("A.1", {"F.Cu": [rect(5, 10, 7, 12)]}),
        cc.Pad("B.1", {"F.Cu": [rect(33, 10, 35, 12)], "B.Cu": [rect(33, 10, 35, 12)]}),
    ]
    copper = cc.NetCopper(
        "P",
        fills={"F.Cu": [rect(5, 10, 35, 12)], "B.Cu": [rect(20, 10, 35, 12)]},
        pads=pads,
        vias=[cc.Via((21, 11), 0.3, ("F.Cu", "B.Cu"))],
    )
    return copper, cc.Stack(("F.Cu", "B.Cu"), (35, 35), (1.5,))


def test_python_and_scipy_meshes_are_the_same() -> None:
    copper, stack = _strip_copper()
    fast = cc.build_mesh(copper, stack, 0.25, terminals=["A.1", "B.1"], max_cells=10**6)
    slow = cc.build_mesh(
        copper, stack, 0.25, terminals=["A.1", "B.1"], max_cells=10**6, vectorised=False
    )
    assert (fast.nodes, fast.cells, fast.vias_used) == (slow.nodes, slow.cells, slow.vias_used)
    a, b = cc.solve(fast, "A.1", "B.1"), cc.solve(slow, "A.1", "B.1")
    assert b.resistance_ohm == pytest.approx(a.resistance_ohm, rel=1e-6)


def test_a_deadline_stops_the_python_solver() -> None:
    copper, stack = _strip_copper()
    mesh = cc.build_mesh(
        copper, stack, 0.25, terminals=["A.1", "B.1"], max_cells=10**6, vectorised=False
    )
    with pytest.raises(cc.SolveTimeoutError):
        cc.solve(mesh, "A.1", "B.1", deadline=0.0)


def test_rasterising_takes_cell_centres() -> None:
    grid = cc.Grid(0, 0, 1, 10, 10)
    assert cc.cells_of([rect(1, 1, 3, 2)], grid) == {(1, 1), (2, 1)}
    # A ring with a hole joined to its edge by a cut, as KiCad stores a fill.
    ring = [(0, 0), (6, 0), (6, 6), (0, 6), (0, 3), (2, 3), (2, 4), (4, 4), (4, 2), (2, 2)]
    ring += [(2, 3), (0, 3)]
    cells = cc.cells_of([ring], grid)
    assert (2, 2) not in cells
    assert (3, 3) not in cells
    assert (1, 1) in cells
    assert (5, 5) in cells


def test_too_many_cells_is_refused() -> None:
    copper, stack = _strip_copper()
    with pytest.raises(cc.GeometryError) as caught:
        cc.build_mesh(copper, stack, 0.05, terminals=["A.1", "B.1"], max_cells=1000)
    assert caught.value.reason == "too_many_cells"


# With KiCad -------------------------------------------------------------------------------------

GROUND = {"paths": [{"net": "GND", "source": "C1.2", "sink": "C2.2", "grid_mm": 0.2}]}


@pytest.mark.kicad
async def test_live_and_saved_boards_give_the_same_answer(
    live_r2: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = Tools(live_r2.parent)
    name = str(live_r2)
    data = live_r2.read_bytes()
    outline = [{"x": x, "y": y} for x, y in ((1, 1), (49, 1), (49, 39), (1, 39))]
    for layer in ("F.Cu", "B.Cu"):
        await tools.ok("add_zone", board=name, net="GND", layer=layer, outline=outline)
    await tools.ok("refill_zones", board=name)
    live = await tools.ok("solve_copper_current", board=name, board_source="live", **GROUND)
    assert live["source"] == "live"
    saved = tmp_path / "saved" / live_r2.name
    saved.parent.mkdir()
    shutil.copy(live_r2.with_suffix(".kicad_pro"), saved.with_suffix(".kicad_pro"))
    read = await read_board(ToolContext(tools.server, "test", (), "default", False), name)
    saved.write_bytes(read.board.document.to_bytes())
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    copy = await Tools(saved.parent).ok(
        "solve_copper_current", board=str(saved), board_source="saved", **GROUND
    )
    a, b = live["paths"][0], copy["paths"][0]
    assert a["status"] == b["status"] == "solved"
    assert (a["cells"], a["nodes"], a["vias"]) == (b["cells"], b["nodes"], b["vias"])
    assert a["resistance_mohm"] == pytest.approx(b["resistance_mohm"], rel=1e-9)
    # The fill KiCad made reaches both pads, which the thermal spokes join to it.
    assert 0 < a["resistance_mohm"] < 50
    assert live_r2.read_bytes() == data  # nothing was saved


@pytest.mark.kicad
async def test_refill_fills_only_a_private_copy(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = private_tools(kicad_install, tmp_path, monkeypatch)
    made = f_r2(tools.major)
    pour(made, layer="F.Cu")
    board = made.write(tmp_path / "p")
    before = board.read_bytes()
    error = await tools.fail("solve_copper_current", board=str(board), **GROUND)
    assert error["reason"] == "no_zone_fill"
    if tools.major == 9:
        error = await tools.fail(
            "solve_copper_current", board=str(board), refill_zones=True, **GROUND
        )
        assert error["capability"] == "cli_zone_fill_save"
    else:
        body = await tools.ok("solve_copper_current", board=str(board), refill_zones=True, **GROUND)
        assert body["fills"] == "refilled_copy"
        assert body["paths"][0]["status"] == "solved"
        assert "fills_as_stored" not in {w["code"] for w in body["warnings"]}
    assert board.read_bytes() == before
