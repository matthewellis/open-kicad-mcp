# SPDX-License-Identifier: Apache-2.0
"""The placement tools on closed boards, without kicad-cli."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import parse_file
from tests.helpers import Tools

from .boards import (
    Pad,
    Part,
    bga,
    rectangle,
    rule_area,
    soic,
    track,
    two,
    via,
    write_board,
)

THT = (Pad("1", 0, 0, "+3V3", (1.7, 1.7), 1), Pad("2", 0, 2.54, "GND", (1.7, 1.7), 1))


def basic(**changes: Part) -> list[Part]:
    """F-basic: U1 with C1 beside it, C2 far away, R1 and the connector J1 near the edge."""
    parts = {
        "U1": soic("U1", 25, 20, {"8": "+3V3", "4": "GND"}),
        "C1": two("C1", 30, 24, "+3V3", "GND", value="100nF"),
        "C2": two("C2", 45, 35, "+3V3", "GND", value="100nF"),
        "R1": two("R1", 10, 10),
        "J1": Part("J1", 2, 20, THT, courtyard=[(-1, -1), (1, -1), (1, 3.6), (-1, 3.6)]),
    }
    return list({**parts, **changes}.values())


def board(tmp_path: Path, parts: list[Part], **options: Any) -> str:
    return str(write_board(tmp_path / "b", parts, **options))


def positions(path: str) -> dict[str, tuple[float, float, float]]:
    found = {}
    for node in parse_file(Path(path)).root.find_all("footprint"):
        name = next(p.get(1) for p in node.find_all("property") if p.get(0) == "Reference")
        at = node.find("at")
        assert at is not None
        found[name] = (at.get_float(0), at.get_float(1), at.get_float(2) or 0.0)
    return found  # type: ignore[return-value]


async def unchanged(tools: Tools, path: str, tool: str, **arguments: Any) -> dict[str, Any]:
    before = Path(path).read_bytes()
    body = await tools.ok(tool, board=path, **arguments)
    assert Path(path).read_bytes() == before
    return body


async def score(tools: Tools, path: str, **arguments: Any) -> dict[str, Any]:
    return await unchanged(tools, path, "score_placement", **arguments)


# score_placement --------------------------------------------------------------------------------


async def test_scn_sc_plc_001_pass_with_cap(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, basic(C2=two("C2", 40, 30, "X", "GND", value="1k")))
    body = await score(tools, path)
    assert (body["verdict"], body["score"]) == ("pass", 100)
    [c1] = body["decoupling_associations"]
    assert (c1["reference"], c1["status"], c1["qualifying_net"]) == ("C1", "within_limit", "+3V3")
    assert body["drc"]["ran"] is False
    assert body["footprints_scored"] == 5


async def test_scn_sc_plc_002_cap_too_far(tools: Tools, tmp_path: Path) -> None:
    body = await score(tools, board(tmp_path, basic()))
    assert (body["verdict"], body["score"]) == ("pass", 85)
    [deduction] = body["deductions"]
    assert (deduction["kind"], deduction["points"]) == ("decoupling", 15)
    assert deduction["references"] == ["C2", "U1"]


async def test_scn_sc_plc_003_overlaps(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path / "1", basic(R1=two("R1", 10, 10), R2=two("R2", 11, 10)))
    body = await score(tools, path, drc_evidence="off")
    assert body["verdict"] == "hard_fail"
    [failure] = body["hard_failures"]
    assert (failure["references"], failure["evidence"]) == (["R1", "R2"], "geometry")
    assert [d["points"] for d in body["deductions"] if d["kind"] == "courtyard_overlap"] == [20]
    path = board(tmp_path / "2", basic(R2=two("R2", 11, 10, back=True)))
    assert (await score(tools, path))["hard_failures"] == []
    # Without kicad-cli, auto has nothing to confirm with: the boxes decide.
    path = board(tmp_path / "3", basic(R1=two("R1", 10, 10), R2=two("R2", 11, 10)))
    body = await score(tools, path)
    assert body["verdict"] == "hard_fail"
    assert body["drc"]["ran"] is False
    error = await tools.fail("score_placement", board=path, drc_evidence="require")
    assert error["kind"] in ("external_tool_failed", "not_found")


async def test_scn_sc_plc_004_no_outline(tools: Tools, tmp_path: Path) -> None:
    body = await score(tools, board(tmp_path, basic(), edge=None))
    assert (body["verdict"], body["outline_shape"]) == ("outline_missing", "missing")


async def test_scn_sc_plc_005_rounded_outline(tools: Tools, tmp_path: Path) -> None:
    far = Part("J1", 25, 20, THT, courtyard=(2, 5))
    body = await score(tools, board(tmp_path, basic(J1=far, U1=soic("U1", 40, 10, {})), radius=2))
    assert (body["verdict"], body["outline_shape"]) == ("outline_unproven", "unproven")
    assert body["connector_edges"] == []
    assert not [d for d in body["deductions"] if d["kind"] in ("connector_edge", "outside_outline")]


async def test_scn_sc_plc_006_ground_only(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, basic(C2=two("C2", 45, 35, "GND", "GND", value="100n")))
    body = await score(tools, path)
    assert {"reference": "C2", "value": "100n", "reason": "ground_only"} in body[
        "unproven_decoupling_caps"
    ]
    assert "C2" in body["uncoupled_caps"]
    assert not [d for d in body["deductions"] if "C2" in d["references"]]


async def test_scn_sc_plc_007_interface_filter(tools: Tools, tmp_path: Path) -> None:
    cap = two("C2", 4.5, 21, "+3V3", "GND", value="0.1uF")
    body = await score(tools, board(tmp_path, basic(C2=cap)))
    [filter_cap] = body["interface_filter_caps"]
    assert (filter_cap["reference"], filter_cap["connector"]) == ("C2", "J1")
    assert body["score"] == 100


async def test_scn_sc_plc_008_connector_edge(tools: Tools, tmp_path: Path) -> None:
    far = Part("J1", 12, 25, THT, courtyard=(2, 5))
    body = await score(tools, board(tmp_path, basic(J1=far)))
    assert [d["points"] for d in body["deductions"] if d["kind"] == "connector_edge"] == [15]
    assert body["connector_edges"] == [{"reference": "J1", "edge_distance": 12.0}]


async def test_outside_the_outline(tools: Tools, tmp_path: Path) -> None:
    # Pads off the board fail; a courtyard over the edge with the pads inside needs DRC.
    path = board(tmp_path / "1", basic(R1=two("R1", 52, 10)))
    body = await score(tools, path)
    assert [f["kind"] for f in body["hard_failures"]] == ["outside_outline"]
    path = board(tmp_path / "2", basic(R1=two("R1", 48.8, 10)))
    body = await score(tools, path)
    assert body["verdict"] == "needs_evidence"
    assert body["needs_evidence"][0]["references"] == ["R1"]


def test_decoupling_values() -> None:
    from open_kicad_mcp.kicad.placement.score import decoupling_limit, is_ground

    assert [
        decoupling_limit(v) for v in ("100nF", ".1u", "0.1µF 16V", "1uF", "10u", "4.7u", "1k")
    ] == [
        2.5,
        2.5,
        2.5,
        5.0,
        10.0,
        None,
        None,
    ]
    assert [is_ground(n) for n in ("/GND", "AGND", "VSS_A", "0V", "GNDA", "SIG")] == [
        True,
        True,
        True,
        True,
        True,
        False,
    ]


# place_decoupling_caps --------------------------------------------------------------------------


async def test_scn_sc_plc_009_row_dry_run(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, basic())
    body = await unchanged(
        tools, path, "place_decoupling_caps", ic_reference="U1", capacitor_references=["C2"]
    )
    assert (body["side"], body["plan_status"]) == ("bottom", "applicable")
    [move] = body["planned_moves"]
    # U1's courtyard ends at y 22.7; C2's box is 1.5 high and starts 0.5 below it, centred.
    assert move["to"] == {"x": 25.0, "y": 23.95}
    assert body["score_after_plan"] > body["score_before"]
    again = await tools.ok(
        "place_decoupling_caps", board=path, ic_reference="U1", capacitor_references=["C2"]
    )
    assert again["plan_revision"] == body["plan_revision"]
    done = await tools.ok(
        "place_decoupling_caps",
        board=path,
        ic_reference="U1",
        capacitor_references=["C2"],
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert (done["source"], done["changed"], done["score_after"]) == ("file", True, 100)
    assert done["applied"] == [{"reference": "C2", "x": 25.0, "y": 23.95, "rotation": 0.0}]
    assert positions(path)["C2"][:2] == (25.0, 23.95)


async def test_scn_sc_plc_010_no_improvement(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, basic(C2=two("C2", 25, 23.95, "+3V3", "GND", value="100nF")))
    args = {"ic_reference": "U1", "capacitor_references": ["C2"]}
    body = await unchanged(tools, path, "place_decoupling_caps", **args)
    assert body["plan_status"] == "blocked"
    assert [b["code"] for b in body["blocking_reasons"]] == ["no_score_improvement"]
    before = Path(path).read_bytes()
    error = await tools.fail(
        "place_decoupling_caps",
        board=path,
        **args,
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "no_score_improvement")
    assert Path(path).read_bytes() == before
    error = await tools.fail(
        "place_decoupling_caps", board=path, **args, dry_run=False, expected_plan_revision="p1:0"
    )
    assert error["kind"] == "stale_target"


async def test_scn_sc_plc_011_bad_references(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, basic())
    for caps in (["C9"], ["C2", "C2"], ["U1"], []):
        error = await tools.fail(
            "place_decoupling_caps", board=path, ic_reference="U1", capacitor_references=caps
        )
        assert error["kind"] == "invalid_argument", caps
    error = await tools.fail(
        "place_decoupling_caps", board=path, ic_reference="U9", capacitor_references=["C2"]
    )
    assert error["kind"] == "invalid_argument"


async def test_row_sides_and_obstacles(tools: Tools, tmp_path: Path) -> None:
    area = rule_area([(26, 10), (40, 10), (40, 30), (26, 30)], footprints=True)
    path = board(tmp_path, basic(C1=two("C1", 45, 5, "+3V3", "GND")), items=[area])
    body = await tools.ok(
        "place_decoupling_caps",
        board=path,
        ic_reference="U1",
        capacitor_references=["C2", "C1"],
        side="right",
        spacing=0.25,
    )
    assert [m["reference"] for m in body["planned_moves"]] == ["C1", "C2"]
    assert {m["to"]["x"] for m in body["planned_moves"]} == {28.7 + 0.25 + 1.5}
    assert "in_keepout" in [b["code"] for b in body["blocking_reasons"]]


# plan_bga_fanout --------------------------------------------------------------------------------


async def test_scn_sc_plc_013_bga_fanout(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, [bga("U1", 25, 20)])
    body = await unchanged(tools, path, "plan_bga_fanout", reference="U1")
    assert (body["pitch_detected"], body["pads_total"], body["pads_outer_ring"]) == (0.8, 36, 20)
    assert (len(body["vias"]), body["track_width"], body["layer"]) == (16, 0.15, "F.Cu")
    assert body["plan_status"] == "applicable"
    step = round(0.55 * 0.8 / math.sqrt(2), 6)
    b2 = next(v for v in body["vias"] if v["pad"] == "B2")
    assert (b2["x"], b2["y"]) == (pytest.approx(23.8 - step), pytest.approx(18.8 - step))
    inline = await unchanged(tools, path, "plan_bga_fanout", reference="U1", strategy="inline")
    pads = {s["pad"]: s["from"] for s in inline["stubs"]}
    for v in inline["vias"]:
        assert v["y"] == pads[v["pad"]]["y"]
        assert abs(abs(v["x"] - pads[v["pad"]]["x"]) - 0.8) < 1e-6
    assert inline["plan_status"] == "blocked"
    assert "via_hits_other_net_pad" in {b["code"] for b in inline["blocking_reasons"]}
    done = await tools.ok(
        "plan_bga_fanout",
        board=path,
        reference="U1",
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert (done["items_created"], done["changed"]) == (32, True)
    root = parse_file(Path(path)).root
    assert (len(list(root.find_all("via"))), len(list(root.find_all("segment")))) == (16, 16)


async def test_scn_sc_plc_014_irregular_grid(tools: Tools, tmp_path: Path) -> None:
    odd = Part("U1", 20, 20, (Pad("1", 0, 0, "A"), Pad("2", 1, 0, "B"), Pad("3", 2.5, 0.3, "C")))
    path = board(tmp_path, [odd, bga("U2", 30, 20)])
    error = await tools.fail("plan_bga_fanout", board=path, reference="U1")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "not_a_grid")
    error = await tools.fail(
        "plan_bga_fanout", board=path, reference="U2", via_diameter=0.3, via_drill=0.3
    )
    assert error["kind"] == "invalid_argument"
    body = await tools.ok("plan_bga_fanout", board=path, reference="U2", track_width=0.09)
    assert body["track_width"] == 0.09
    assert body["min_clearance"] > 0


# plan_placement ---------------------------------------------------------------------------------


async def test_scn_sc_plc_015_grouped_by_nets(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path / "1", basic())
    args = {"strategy": "grouped", "group_by": "nets"}
    body = await unchanged(tools, path, "plan_placement", **args)
    assert body["groups"][0] == {"key": "cluster-1", "references": ["C1", "C2", "J1", "U1"]}
    assert (
        body["plan_revision"]
        == (await tools.ok("plan_placement", board=path, **args))["plan_revision"]
    )
    assert body["metrics"]["overlaps_after"] == 0
    rounded = board(tmp_path / "2", basic(), radius=2)
    body = await tools.ok("plan_placement", board=rounded, **args)
    assert body["plan_status"] == "blocked"
    assert "outline_unproven" in [b["code"] for b in body["blocking_reasons"]]


def stacked() -> list[Part]:
    nets = {"1": "A", "2": "B", "3": "C", "4": "GND", "5": "D", "8": "+3V3"}
    return [
        soic("U1", 25, 20, nets),
        two("C1", 25, 20, "+3V3", "GND", value="100n"),
        two("C2", 25, 20, "A", "GND"),
        two("C3", 25, 20, "B", "GND"),
        two("C4", 25, 20, "C", "D"),
        two("R9", 5, 5, locked=True),
    ]


async def test_scn_sc_plc_016_connectivity(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, stacked())
    args = {"strategy": "connectivity"}
    body = await unchanged(tools, path, "plan_placement", **args)
    metrics = body["metrics"]
    assert metrics["overlaps_before"] > 0
    assert metrics["overlaps_after"] == 0
    assert (
        metrics["hpwl_after"] <= metrics["hpwl_before"]
        or metrics["overlaps_after"] < metrics["overlaps_before"]
    )
    assert metrics["converged"], body["blocking_reasons"]
    assert body["plan_status"] == "applicable", body["blocking_reasons"]
    again = await tools.ok("plan_placement", board=path, **args)
    assert (again["plan_revision"], again["planned_moves"]) == (
        body["plan_revision"],
        body["planned_moves"],
    )
    assert "R9" not in {m["reference"] for m in body["planned_moves"]}
    assert {"reference": "R9", "reason": "locked"} in body["fixed"]
    planned = {
        m["reference"]: {"x": m["to"]["x"], "y": m["to"]["y"], "rotation": m["to"]["rotation"]}
        for m in body["planned_moves"]
    }
    check = await tools.ok("check_courtyard_overlaps", board=path, positions=planned)
    assert check["overlaps"] == []
    done = await tools.ok(
        "plan_placement",
        board=path,
        **args,
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert done["applied_count"] == len(planned)
    placed = positions(path)
    for name, where in planned.items():
        assert placed[name] == (where["x"], where["y"], where["rotation"])
    blocked = await tools.ok("plan_placement", board=path, **args, max_displacement=0.1)
    path2 = board(tmp_path / "again", stacked())
    blocked = await tools.ok("plan_placement", board=path2, **args, max_displacement=0.1)
    assert "displacement_exceeded" in [b["code"] for b in blocked["blocking_reasons"]]


async def test_scn_sc_plc_017_scoped(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, stacked())
    bounds = {"x1": 30, "y1": 15, "x2": 45, "y2": 30}
    body = await tools.ok(
        "plan_placement",
        board=path,
        strategy="connectivity",
        references=["C1", "C2"],
        bounds=bounds,
    )
    assert {m["reference"] for m in body["planned_moves"]} <= {"C1", "C2"}
    check = await tools.ok(
        "check_courtyard_overlaps",
        board=path,
        references=["C1", "C2"],
        positions={m["reference"]: m["to"] for m in body["planned_moves"]},
        outline=bounds,
    )
    assert check["boundary_violations"] == []
    assert {f["reason"] for f in body["fixed"]} == {"locked", "not_selected"}


async def test_scn_sc_plc_018_nothing_to_optimise(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, stacked())
    error = await tools.fail(
        "plan_placement", board=path, strategy="connectivity", references=["C1"]
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "nothing_to_optimise")


async def test_scn_sc_plc_019_grouped_by_sheet(tools: Tools, tmp_path: Path) -> None:
    root, child, grandchild = "/aaaa", "/aaaa/bbbb", "/aaaa/bbbb/cccc"
    parts = [
        two("R1", 25, 20, "A", "B", path=f"{root}/1"),
        two("R2", 25, 20, "B", "C", path=f"{root}/2"),
        two("R3", 25, 20, "C", "D", path=f"{child}/3"),
        two("R4", 25, 20, "D", "E", path=f"{child}/4"),
        two("R5", 25, 20, "E", "F", path=f"{grandchild}/5"),
        two("R6", 25, 20, "F", "G"),
        two("R7", 1.5, 1, locked=True),
    ]
    path = board(tmp_path, parts)
    args = {"strategy": "grouped", "group_by": "sheet"}
    body = await tools.ok("plan_placement", board=path, **args)
    assert body["plan_status"] == "applicable", body["blocking_reasons"]
    assert {g["key"]: g["references"] for g in body["groups"]} == {
        "/aaaa": ["R1", "R2"],
        "/aaaa/bbbb": ["R3", "R4"],
        "/aaaa/bbbb/cccc": ["R5"],
        "board-only": ["R6"],
    }
    await tools.ok(
        "plan_placement",
        board=path,
        **args,
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    check = await tools.ok("check_courtyard_overlaps", board=path)
    assert check["overlaps"] == []
    assert check["boundary_violations"] == []
    assert positions(path)["R7"] == (1.5, 1.0, 0.0)
    placed = positions(path)
    # Each sheet's parts lie together: R3 and R4 are next to each other.
    assert math.dist(placed["R3"][:2], placed["R4"][:2]) < 6


async def test_plans_avoid_keepouts(tools: Tools, tmp_path: Path) -> None:
    area = rule_area([(0, 0), (50, 0), (50, 15), (0, 15)], footprints=True)
    path = board(tmp_path, stacked()[:5], items=[area])
    for strategy in ("connectivity", "grouped"):
        body = await tools.ok("plan_placement", board=path, strategy=strategy)
        assert body["plan_status"] == "applicable", (strategy, body["blocking_reasons"])
        for move in body["planned_moves"]:
            assert move["to"]["y"] > 15


# check_courtyard_overlaps -----------------------------------------------------------------------


async def test_scn_sc_plc_020_courtyards(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path / "1", [two("R1", 10, 10), two("R2", 10, 10), two("R3", 49, 20)])
    body = await unchanged(tools, path, "check_courtyard_overlaps")
    [hit] = body["overlaps"]
    assert (hit["a"], hit["b"], hit["overlap_area"], hit["kicad_reports"]) == (
        "R1",
        "R2",
        4.5,
        True,
    )
    assert body["boundary_violations"][0]["exceeds"] == {"right": 0.5}
    moved = await tools.ok(
        "check_courtyard_overlaps", board=path, positions={"R2": {"x": 20, "y": 20}}
    )
    assert moved["overlaps"] == []
    assert moved["summary"]["virtual_placements"] == 1
    # references chooses the parts to check, not the parts that can be in their way.
    alone = await tools.ok("check_courtyard_overlaps", board=path, references=["R2"])
    assert [(o["a"], o["b"]) for o in alone["overlaps"]] == [("R1", "R2")]
    assert alone["summary"]["checked"] == 1
    virtual = {"R3": {"x": 10.5, "y": 10}}
    alone = await tools.ok(
        "check_courtyard_overlaps", board=path, references=["R3"], positions=virtual
    )
    assert sorted((o["a"], o["b"]) for o in alone["overlaps"]) == [("R1", "R3"), ("R2", "R3")]
    clearance = await tools.ok("check_placement_clearance", board=path, references=["R2"])
    assert {(v["a"], v["b"]) for v in clearance["violations"]} == {("R1", "R2")}
    body = await tools.ok("check_courtyard_overlaps", board=path, include_boundary=False)
    assert body["boundary_violations"] == []
    assert body["summary"]["boundary_checked"] is False
    error = await tools.fail(
        "check_courtyard_overlaps", board=path, positions={"X1": {"x": 1, "y": 1}}
    )
    assert error["kind"] == "not_found"
    rounded = board(tmp_path / "2", [two("R3", 49, 20)], radius=2)
    body = await tools.ok("check_courtyard_overlaps", board=rounded)
    assert body["summary"]["boundary_checked"] is False
    assert body["summary"]["boundary_note"]


async def test_courtyards_as_kicad_sees_them(tools: Tools, tmp_path: Path) -> None:
    """These match what kicad-cli 9.0.6 and 10.0.6 report; see test_placement_kicad.py."""
    ring = [*rectangle(10, 10)]
    hole = tuple(_ring(rectangle(8, 8), "U1h"))
    parts = [
        two("R1", 10, 10),
        two("R2", 12.995, 10),  # 5 um: KiCad shrinks each courtyard by that much
        two("R3", 30, 10, rotation=45),
        two("R4", 32.2, 10, rotation=45),  # the boxes meet, the turned rectangles do not
        Part("U1", 20, 30, courtyard=ring, extra=hole),
        two("R5", 20, 30),  # inside U1's ring
        two("R6", 40, 30, extra=tuple(_ring(rectangle(3, 1.5), "R6b", "B.CrtYd"))),
        two("R7", 40, 30, back=True),
    ]
    body = await tools.ok("check_courtyard_overlaps", board=board(tmp_path, parts))
    found = {(o["a"], o["b"]): o["kicad_reports"] for o in body["overlaps"]}
    assert found == {
        ("R1", "R2"): False,
        ("R3", "R4"): False,
        ("R5", "U1"): False,
        ("R6", "R7"): True,
    }


def _ring(points: list[tuple[float, float]], key: str, layer: str = "F.CrtYd") -> Any:
    from .boards import courtyard_ring

    return courtyard_ring(points, key, layer)


# check_placement_clearance ----------------------------------------------------------------------


async def test_scn_sc_plc_021_clearance(tools: Tools, tmp_path: Path) -> None:
    path = board(
        tmp_path,
        [two("R1", 10, 10, "A", "B"), two("R2", 10, 10, "C", "D"), two("R3", 30, 10, back=True)],
    )
    body = await unchanged(tools, path, "check_placement_clearance")
    assert body["clear"] is False
    assert {"courtyard_overlap", "body_overlap", "pad_clearance"} <= set(body["summary"])
    pad = next(v for v in body["violations"] if v["type"] == "pad_clearance")
    assert pad["copper_gap"] == 0
    body = await tools.ok(
        "check_placement_clearance",
        board=path,
        references=["R3"],
        same_side_only=False,
        margin=10,
    )
    assert body["violation_count"] > 0
    # R3 is on the back, so every part that could be in its way is on the other side.
    body = await tools.ok("check_placement_clearance", board=path, references=["R3"], margin=10)
    assert body["clear"] is True


# get_ratsnest -----------------------------------------------------------------------------------


async def test_scn_sc_plc_022_ratsnest(tools: Tools, tmp_path: Path) -> None:
    parts = [
        two("R1", 10, 10, "N", "M"),
        two("R2", 20, 10, "N", "M"),
        two("R3", 30, 10, "P"),
        two("R4", 30, 20, "P"),
        two("R5", 40, 20, "P"),
    ]
    joined = [*track("N", (9.2, 10), (9.2, 5), (19.2, 5), (19.2, 10)), via("M", 15, 10)]
    path = board(tmp_path, parts, items=joined)
    body = await unchanged(tools, path, "get_ratsnest", nets=["N"])
    [net] = body["nets"]
    assert (net["segment_count"], net["segments"][0]["length"]) == (1, 10.0)
    assert net["segments"][0]["from"] == {"reference": "R1", "pad": "1", "item": "pad"}
    error = await tools.fail("get_ratsnest", board=path, max_pads_per_net=1)
    assert error["kind"] == "invalid_argument"
    body = await tools.ok("get_ratsnest", board=path, max_pads_per_net=2)
    assert {n["net"]: n.get("skipped") for n in body["nets"]} == {"M": None, "N": None, "P": True}
    body = await tools.ok("get_ratsnest", board=path, consider_copper=True)
    counts = {n["net"]: n["segment_count"] for n in body["nets"]}
    # The via touches neither pad of M, so it needs a line of its own.
    assert counts == {"M": 2, "N": 0, "P": 2}
    assert body["copper_considered"]
    body = await tools.ok("get_ratsnest", board=path, nets=["N", "nothing"])
    assert [w["code"] for w in body["warnings"]] == ["net_not_found"]


async def test_crossing_tracks_join(tools: Tools, tmp_path: Path) -> None:
    """As in KiCad 9 and 10: tracks that cross are joined, and loose copper is one more node."""
    parts = [two("R1", 10, 10, "N"), two("R2", 20, 20, "N")]
    crossing = [*track("N", (9.2, 10), (20, 10)), *track("N", (15, 5), (15, 15), (19.2, 15))]
    path = board(tmp_path / "1", parts, items=crossing)
    body = await tools.ok("get_ratsnest", board=path, consider_copper=True)
    [segment] = body["nets"][0]["segments"]
    assert segment["from"]["item"] == "track"
    assert segment["to"]["reference"] == "R2"
    loose = [*track("N", (30, 30), (35, 30))]
    body = await tools.ok(
        "get_ratsnest", board=board(tmp_path / "2", parts, items=loose), consider_copper=True
    )
    assert body["segment_count"] == 2


async def test_kicad_9_board(tools: Tools, tmp_path: Path) -> None:
    path = board(tmp_path, basic(), major=9)
    body = await tools.ok("get_ratsnest", board=path)
    assert body["net_count"] == 2
    body = await tools.ok(
        "place_decoupling_caps", board=path, ic_reference="U1", capacitor_references=["C2"]
    )
    done = await tools.ok(
        "place_decoupling_caps",
        board=path,
        ic_reference="U1",
        capacitor_references=["C2"],
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert done["changed"]
    assert positions(path)["C2"][:2] == (25.0, 23.95)
