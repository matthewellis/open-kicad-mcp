# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import math
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc, facts_of
from open_kicad_mcp.kicad.sexpr import build
from tests.helpers import Tools

from .boards import Part, channel, routed, two, uid, write_board
from .test_placement import positions, unchanged


def channels(tmp_path: Path, *extra: Part, major: int = 10, items: Any = ()) -> str:
    parts = [*channel(1, 10, 10), *channel(2, 30, 10), *extra]
    return str(write_board(tmp_path / "mc", parts, major=major, items=items))


async def apply(tools: Tools, tool: str, **arguments: Any) -> dict[str, Any]:
    plan = await tools.ok(tool, **arguments)
    revision = plan["plan_revision"]
    return await tools.ok(tool, **arguments, dry_run=False, expected_plan_revision=revision)


# generate_placement_rule_areas ------------------------------------------------------------------


async def test_scn_sc_inv_plc_001(tools: Tools, tmp_path: Path) -> None:
    path = channels(tmp_path)
    before = Path(path).read_bytes()
    plan = await tools.ok("generate_placement_rule_areas", board=path, source="sheet", margin=1)
    assert Path(path).read_bytes() == before
    areas = plan["plan"]["areas"]
    assert [a["name"] for a in areas] == ["/ch1/", "/ch2/"]
    assert areas[0]["footprints"] == ["C101", "R101", "U101"]
    xs = [p["x"] for p in areas[0]["outline"]]
    ys = [p["y"] for p in areas[0]["outline"]]
    assert (min(xs), min(ys), max(xs), max(ys)) == (7.5, 8.25, 19.25, 16.5)
    assert areas[0]["overlaps_with"] == []
    assert plan["plan_status"] == "applicable"

    done = await apply(tools, "generate_placement_rule_areas", board=path, source="sheet", margin=1)
    assert done["changed"] is True
    assert len(done["uuids"]) == 2
    zones = await tools.ok("list_zones", board=path)
    found = {z["name"]: z for z in zones["zones"]}
    assert found["/ch2/"]["placement"] == {"source_type": "sheet", "source": "/ch2/"}
    assert found["/ch2/"]["keepouts"] == dict.fromkeys(
        ("copper_fill", "tracks", "vias", "pads", "footprints"), False
    )
    again = await apply(
        tools, "generate_placement_rule_areas", board=path, source="sheet", margin=1
    )
    assert again["changed"] is False
    assert again["uuids"] == done["uuids"]
    assert {a["status"] for a in again["plan"]["areas"]} == {"unchanged"}

    wider = await apply(
        tools, "generate_placement_rule_areas", board=path, source="sheet", margin=2
    )
    assert [r["name"] for r in wider["plan"]["replaced"]] == ["/ch1/", "/ch2/"]
    zones = await tools.ok("list_zones", board=path)
    assert sorted(z["name"] for z in zones["zones"]) == ["/ch1/", "/ch2/"]


async def test_scn_sc_inv_plc_002(tools: Tools, tmp_path: Path) -> None:
    path = channels(tmp_path, major=9)
    error = await tools.fail("generate_placement_rule_areas", board=path, source="component_class")
    assert error["kind"] == "unsupported_capability"
    assert (error["capability"], error["required_version"]) == ("fmt_component_classes_pcb", "10")
    error = await tools.fail("generate_placement_rule_areas", board=path, source="group")
    assert error["capability"] == "fmt_zone_group_placement"
    done = await apply(tools, "generate_placement_rule_areas", board=path, source="sheet")
    assert done["changed"] is True


async def test_rule_area_options(tools: Tools, tmp_path: Path) -> None:
    lone = two("R9", 30, 30, sheet="/other/", footprint="test:R")
    path = channels(tmp_path, lone)
    hull = await tools.ok(
        "generate_placement_rule_areas",
        board=path,
        source="sheet",
        sources=["/ch1/"],
        shape="convex_hull",
        margin=0.5,
        layer="front",
        name_pattern="CH {index} {source}",
    )
    [area] = hull["plan"]["areas"]
    assert area["name"] == "CH 1 /ch1/"
    assert len(area["outline"]) > 8
    # The hull is smaller than the box around the same parts.
    assert area["area"] < (19.25 - 7.5 - 1) * (16.5 - 8.25 - 1)
    few = await tools.ok(
        "generate_placement_rule_areas", board=path, source="sheet", min_footprints=2
    )
    assert few["plan"]["skipped"] == [{"source": "/other/", "reason": "below_min"}]
    error = await tools.fail(
        "generate_placement_rule_areas", board=path, source="sheet", sources=["/ch9/"]
    )
    assert (error["kind"], error["reason"], error["names"]) == (
        "invalid_argument",
        "unknown_source",
        ["/ch9/"],
    )
    close = await tools.ok("generate_placement_rule_areas", board=path, source="sheet", margin=6)
    assert close["plan"]["areas"][0]["overlaps_with"] == ["/ch2/"]
    error = await tools.fail("generate_placement_rule_areas", board=path, source="component_class")
    assert error["reason"] == "no_component_classes"


async def test_rule_areas_by_class_and_group(tools: Tools, tmp_path: Path) -> None:
    parts = [two("R1", 10, 10, classes=("Power",)), two("R2", 20, 10, classes=("Power",))]
    parts += [two("R3", 10, 30), two("R4", 40, 30)]
    members = build("members", uid("R3"), uid("R4"))
    group = build("group", "pair", build("uuid", uid("group")), members)
    path = write_board(tmp_path / "g", parts, items=[group])
    by_class = await tools.ok(
        "generate_placement_rule_areas", board=str(path), source="component_class"
    )
    assert [a["footprints"] for a in by_class["plan"]["areas"]] == [["R1", "R2"]]
    done = await apply(tools, "generate_placement_rule_areas", board=str(path), source="group")
    assert [a["footprints"] for a in done["plan"]["areas"]] == [["R3", "R4"]]
    zones = await tools.ok("list_zones", board=str(path))
    assert zones["zones"][0]["placement"] == {"source_type": "group", "source": "pair"}
    error = await tools.fail("generate_placement_rule_areas", board=str(path), source="sheet")
    assert (error["kind"], error["reason"]) == ("plan_blocked", "footprints_unlinked")


async def test_unplaced_parts_are_left_out(tools: Tools, tmp_path: Path) -> None:
    far = [two("R1", 300, 10, sheet="/far/"), two("R2", 10, 10, sheet="/near/")]
    path = str(write_board(tmp_path / "f", far))
    plan = await tools.ok("generate_placement_rule_areas", board=path, source="sheet")
    assert plan["plan"]["skipped"] == [{"source": "/far/", "reason": "unplaced"}]


# replicate_layout -------------------------------------------------------------------------------

SCRAMBLED = {"R": (5.0, 5.0, 90.0), "C": (0.0, 0.0, 0.0), "U": (2.0, 12.0, 180.0)}


def multichannel(tmp_path: Path, *extra: Part, major: int = 10, second: Any = None) -> str:
    parts = [*channel(1, 10, 10), *channel(2, 30, 10, second or SCRAMBLED), *extra]
    return str(write_board(tmp_path / "rep", parts, major=major, items=routed()))


def copper(path: str) -> list[dict[str, Any]]:
    board = BoardDoc.parse(Path(path).read_bytes(), file_revision)
    return [facts_of(n) for n in board.items() if n.head in ("segment", "arc", "via")]


def relative(path: str, refs: list[str]) -> list[tuple[float, float]]:
    """Distances and turns of each part against the first, which do not change with a transform."""
    at = positions(path)
    (ax, ay, ar), found = at[refs[0]], []
    for ref in refs[1:]:
        x, y, r = at[ref]
        found.append((round(math.dist((ax, ay), (x, y)), 3), round((r - ar) % 360, 1)))
    return found


async def test_scn_sc_inv_plc_003(tools: Tools, tmp_path: Path) -> None:
    path = multichannel(tmp_path)
    plan = await unchanged(tools, path, "replicate_layout", source={"sheet": "/ch1/"})
    [target] = plan["plan"]["targets"]
    assert target["target"] == "/ch2/"
    assert plan["plan_status"] == "applicable"
    assert [(m["source_ref"], m["target_ref"], m["method"]) for m in target["matched"]] == [
        ("C101", "C201", "sheet_path"),
        ("R101", "R201", "sheet_path"),
        ("U101", "U201", "sheet_path"),
    ]
    assert target["net_map"]["/ch1/MID"] == "/ch2/MID"
    assert target["net_map"]["GND"] == "GND"
    assert target["added"]["tracks"] == 6
    assert target["added"]["vias"] == 1
    ch1 = positions(path)
    done = await tools.ok(
        "replicate_layout",
        board=path,
        source={"sheet": "/ch1/"},
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert done["changed"] is True
    after = positions(path)
    assert all(after[r] == ch1[r] for r in ("R101", "C101", "U101"))
    assert after["C201"] == ch1["C201"]  # the anchor stays
    assert relative(path, ["C201", "R201", "U201"]) == relative(path, ["C101", "R101", "U101"])
    nets = Counter(f["net"] for f in copper(path) if f["type"] == "track")
    assert nets["/ch2/MID"] == 2
    assert nets["GND"] == 8
    again = await apply(tools, "replicate_layout", board=path, source={"sheet": "/ch1/"})
    assert again["changed"] is False


async def test_scn_sc_inv_plc_004(tools: Tools, tmp_path: Path) -> None:
    second = [replace(p, path=None, sheet=None) for p in channel(2, 30, 10, SCRAMBLED)]
    extra = two("R299", 40, 30, footprint="test:R")
    path = str(write_board(tmp_path / "t", [*channel(1, 10, 10), *second, extra], items=routed()))
    arguments: dict[str, Any] = {
        "source": {"references": ["R101", "C101", "U101"]},
        "targets": [{"references": ["R201", "C201", "U201", "R299"]}],
    }
    plan = await tools.ok("replicate_layout", board=path, copy=["placement"], **arguments)
    [target] = plan["plan"]["targets"]
    assert {(m["source_ref"], m["target_ref"], m["method"]) for m in target["matched"]} == {
        ("C101", "C201", "topology"),
        ("R101", "R201", "topology"),
        ("U101", "U201", "topology"),
    }
    assert target["unmatched_target"] == ["R299"]
    assert plan["plan_status"] == "applicable"
    lone = {
        "source": {"references": ["R101", "C101", "U101"]},
        "targets": [{"references": ["R299"]}],
    }
    blocked = await tools.ok("replicate_layout", board=path, copy=["routing"], **lone)
    assert blocked["plan_status"] == "blocked"
    assert blocked["blocking_reasons"][0]["code"] == "unmatched_footprints"


async def test_scn_sc_inv_plc_005(tools: Tools, tmp_path: Path) -> None:
    locked = [replace(p, locked=p.reference == "U201") for p in channel(2, 30, 10, SCRAMBLED)]
    path = str(write_board(tmp_path / "l", [*channel(1, 10, 10), *locked], items=routed()))
    first = await tools.ok("replicate_layout", board=path, source={"sheet": "/ch1/"})
    [target] = first["plan"]["targets"]
    assert target["skipped_locked"] == ["U201"]
    assert "U201" not in [m["reference"] for m in target["moves"]]
    await tools.ok("move_footprint", board=path, reference="R101", x=11, y=10)
    error = await tools.fail(
        "replicate_layout",
        board=path,
        source={"sheet": "/ch1/"},
        dry_run=False,
        expected_plan_revision=first["plan_revision"],
    )
    assert error["kind"] == "stale_target"
    before = positions(path)["U201"]
    await apply(tools, "replicate_layout", board=path, source={"sheet": "/ch1/"})
    assert positions(path)["U201"] == before


async def test_replicate_errors(tools: Tools, tmp_path: Path) -> None:
    path = multichannel(tmp_path)
    for arguments, reason in (
        ({"source": {"sheet": "/ch9/"}}, "unknown_sheet"),
        ({"source": {"references": ["R101"]}}, "targets_required"),
        ({"source": {"sheet": "/ch1/"}, "targets": [{"sheet": "/ch1/"}]}, "target_is_source"),
    ):
        error = await tools.fail("replicate_layout", board=path, **arguments)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    error = await tools.fail(
        "replicate_layout", board=path, source={"sheet": "/ch1/", "references": ["R1"]}
    )
    assert error["kind"] == "invalid_argument"
    lone = str(write_board(tmp_path / "one", channel(1, 10, 10)))
    error = await tools.fail("replicate_layout", board=lone, source={"sheet": "/ch1/"})
    assert error["reason"] == "sheet_not_reused"


async def test_replicate_onto_the_back(tools: Tools, tmp_path: Path) -> None:
    back = [replace(p, back=True) for p in channel(2, 30, 10)]
    path = str(write_board(tmp_path / "b", [*channel(1, 10, 10), *back], items=routed()))
    plan = await apply(tools, "replicate_layout", board=path, source={"sheet": "/ch1/"})
    sides = {m["reference"]: m["side"] for m in plan["plan"]["targets"][0]["moves"]}
    assert set(sides.values()) == {"B"}
    layers = {f["layer"] for f in copper(path) if f["net"] == "/ch2/MID"}
    assert layers == {"B.Cu"}
    assert relative(path, ["C201", "R201", "U201"]) == [
        (d, round((-t) % 360, 1)) for d, t in relative(path, ["C101", "R101", "U101"])
    ]
