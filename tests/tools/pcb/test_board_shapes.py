# SPDX-License-Identifier: Apache-2.0
"""transform_board_shapes on closed KiCad 10 boards."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board.items import facts_of
from open_kicad_mcp.kicad.board.model import BoardDoc
from tests.helpers import Tools

from .inventory_board import uid, write_inventory_board
from .test_board_layers import apply
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]

EDGES = [uid(f"edge{i}") for i in range(4)]


def board_of(path: Path) -> BoardDoc:
    return BoardDoc.parse(path.read_bytes(), lambda d: "r1:x")


def square(x: float, y: float, size: float) -> list[dict[str, float]]:
    return [{"x": x, "y": y}, {"x": x + size, "y": y}, {"x": x + size, "y": y + size},
            {"x": x, "y": y + size}]  # fmt: skip


async def polygon(tools: Tools, path: Path, points: list[dict[str, float]], layer: str) -> str:
    done = await tools.ok(
        "add_board_graphic", board=str(path), kind="polygon", points=points, layer=layer,
        width=0.1, fill="solid",
    )  # fmt: skip
    return done["uuid"]


async def line(tools: Tools, path: Path, a: tuple[float, float], b: tuple[float, float]) -> str:
    done = await tools.ok(
        "add_board_graphic", board=str(path), kind="line", start={"x": a[0], "y": a[1]},
        end={"x": b[0], "y": b[1]}, layer="User.1", width=0.1,
    )  # fmt: skip
    return done["uuid"]


async def transform(tools: Tools, path: Path, **arguments: Any) -> dict[str, Any]:
    return await apply(tools, "transform_board_shapes", board=str(path), **arguments)


async def board_area(tools: Tools, path: Path) -> float:
    stats = await tools.ok("get_board_statistics", board=str(path), engine="okm")
    return stats["board"]["area"]


async def test_scn_inv_pcb_009_fillet_an_outline(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    done = await transform(tools, path, items=EDGES, operation="fillet", radius=3)
    plan = done["plan"]
    assert [row["kind"] for row in plan["created"]] == ["arc"] * 4
    assert {row["uuid"] for row in plan["modified"]} == set(EDGES)
    assert len(done["created"]) == 4
    assert plan["deleted"] == []
    board = board_of(path)
    top = facts_of(board.item(EDGES[0]))  # type: ignore[arg-type]
    assert (top["start"], top["end"]) == ((3, 0), (47, 0))
    for uuid in done["created"]:
        arc = facts_of(board.item(uuid))  # type: ignore[arg-type]
        assert arc["layer"] == "Edge.Cuts"
    # Statistics draw the arcs as chords 0.005 mm inside them.
    area = await board_area(tools, path)
    assert area == pytest.approx(2000 - (4 - math.pi) * 9, abs=0.1)


async def test_fillet_too_large_is_clamped(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    done = await tools.ok(
        "transform_board_shapes", board=str(path), items=EDGES, operation="fillet", radius=30
    )
    assert "fillet_radius_clamped" in [w["code"] for w in done["warnings"]]


async def test_chamfer_and_dogbone(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    done = await transform(tools, path, items=EDGES, operation="chamfer", distance=2)
    assert [row["kind"] for row in done["plan"]["created"]] == ["line"] * 4
    assert await board_area(tools, path) == pytest.approx(2000 - 4 * 2, abs=0.01)
    # An L-shaped plate: one inside corner at (10, 10) takes the dogbone.
    corners = [(0, 0), (20, 0), (20, 10), (10, 10), (10, 20), (0, 20)]
    pairs = zip(corners, [*corners[1:], corners[0]], strict=True)
    lines = [await line(tools, path, a, b) for a, b in pairs]
    bone = await transform(tools, path, items=lines, operation="dogbone", radius=1)
    (arc,) = bone["plan"]["created"]
    assert arc["kind"] == "arc"
    made = facts_of(board_of(path).item(bone["created"][0]))  # type: ignore[arg-type]
    assert made["mid"] == pytest.approx((10, 10))
    reach = 2 * math.cos(math.radians(45))
    assert made["start"] == pytest.approx((10 + reach, 10)) or made["end"] == pytest.approx(
        (10 + reach, 10)
    )


async def test_scn_inv_pcb_010_booleans_and_convert(tools: Tools, tmp_path: Path) -> None:
    for op, area in (("merge", 175), ("subtract", 75), ("intersect", 25)):
        path = write_inventory_board(tmp_path / op)
        a = await polygon(tools, path, square(10, 10, 10), "F.SilkS")
        b = await polygon(tools, path, square(15, 15, 10), "F.SilkS")
        done = await transform(tools, path, items=[a, b], operation=op)
        (row,) = done["plan"]["created"]
        assert row["area"] == pytest.approx(area)
        assert row["layer"] == "F.SilkS"
        assert {r["uuid"] for r in done["plan"]["deleted"]} == {a, b}
        board = board_of(path)
        assert board.item(a) is None
        assert board.item(done["created"][0]) is not None
    path = write_inventory_board(tmp_path / "zone")
    drawing = await polygon(tools, path, square(5, 5, 10), "Dwgs.User")
    done = await transform(
        tools, path, items=[drawing], operation="convert", convert_to="zone", net="GND",
        layer="F.Cu",
    )  # fmt: skip
    assert "zones_need_refill" in [w["code"] for w in done["warnings"]]
    zones = (await tools.ok("list_zones", board=str(path)))["zones"]
    made = next(z for z in zones if z["uuid"] == done["created"][0])
    assert made["net"] == "GND"
    assert made["layers"] == ["F.Cu"]
    assert board_of(path).item(drawing) is None


async def test_scn_inv_pcb_011_heal_and_cutout(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    path.write_text(path.read_text().replace("(start 50 0)", "(start 50 0.05)", 1))
    assert (await tools.ok("get_board_statistics", board=str(path), engine="okm"))["board"] is None
    done = await transform(tools, path, items=EDGES, operation="heal", distance=0.1)
    assert done["plan"]["gaps_closed"] == [{"x": 50, "y": 0.025, "gap": 0.05}]
    assert done["plan"]["open_ends"] == []
    # Both ends moved to the middle of the gap.
    assert await board_area(tools, path) == pytest.approx(2000 - 50 * 0.025 / 2, abs=0.001)

    cut = await transform(
        tools, path, items=[uid("zone")], operation="add_cutout", outline=square(20, 20, 5)
    )
    (row,) = cut["plan"]["modified"]
    assert row["area"] == pytest.approx(48 * 38 - 25)
    zone = facts_of(board_of(path).item(uid("zone")))  # type: ignore[arg-type]
    assert len(zone["cutouts"]) == 1


async def test_zone_operations(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    copied = await transform(
        tools, path, items=[uid("zone")], operation="duplicate_to_layer", layer="F.Cu"
    )
    twin = copied["created"][0]
    assert facts_of(board_of(path).item(twin))["layers"] == ["F.Cu"]  # type: ignore[arg-type]
    similar = await transform(
        tools, path, items=[twin], operation="add_similar_zone", outline=square(60, 0, 10)
    )
    other = similar["created"][0]
    made = facts_of(board_of(path).item(other))  # type: ignore[arg-type]
    assert made["net"] == "GND"
    assert made["layers"] == ["F.Cu"]
    error = await tools.fail(
        "transform_board_shapes", board=str(path), items=[twin, other], operation="merge_zones"
    )
    assert error["reason"] == "zones_do_not_overlap"
    near = await transform(
        tools, path, items=[twin], operation="add_similar_zone", outline=square(45, 5, 20)
    )
    merged = await transform(
        tools, path, items=[twin, near["created"][0], other], operation="merge_zones"
    )
    assert [r["uuid"] for r in merged["plan"]["deleted"]] == [near["created"][0], other]
    assert merged["plan"]["modified"][0]["area"] == pytest.approx(48 * 38 + 400 - 80 + 100 - 25)


async def test_simplify_offset_and_other_conversions(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    wobbly = [{"x": 10 + i, "y": 10 + (0.001 if i % 2 else 0)} for i in range(11)]
    shape = await polygon(tools, path, [*wobbly, {"x": 20, "y": 20}, {"x": 10, "y": 20}], "User.1")
    simple = await transform(tools, path, items=[shape], operation="simplify", tolerance=0.01)
    assert simple["plan"]["modified"][0]["vertex_count"] == 4
    grown = await transform(tools, path, items=[shape], operation="offset", distance=1)
    assert grown["plan"]["created"][0]["area"] == pytest.approx(100 + 40 + math.pi, abs=0.05)
    bigger = grown["created"][0]
    lines = await transform(tools, path, items=[bigger], operation="convert", convert_to="lines",
                            keep_originals=True)  # fmt: skip
    assert len(lines["plan"]["created"]) > 8
    assert lines["plan"]["deleted"] == []
    track_source = await polygon(tools, path, square(30, 30, 5), "User.1")
    tracks = await transform(tools, path, items=[track_source], operation="convert",
                             convert_to="tracks", net="GND", layer="F.Cu")  # fmt: skip
    assert [r["kind"] for r in tracks["plan"]["created"]] == ["track"] * 4
    area = await polygon(tools, path, square(30, 0, 5), "User.1")
    rule = await transform(tools, path, items=[area], operation="convert", convert_to="rule_area",
                           layer="F.Cu")  # fmt: skip
    zone = facts_of(board_of(path).item(rule["created"][0]))  # type: ignore[arg-type]
    assert zone["keepouts"]["copper_fill"] is True
    assert zone["net"] is None
    a = await line(tools, path, (0, 30), (5, 25))
    b = await line(tools, path, (5, 25), (10, 30))
    arc = await transform(tools, path, items=[a, b], operation="convert", convert_to="arc")
    assert arc["plan"]["created"][0]["kind"] == "arc"
    c = await line(tools, path, (0, 35), (5, 34))
    d = await line(tools, path, (8, 30), (9, 25))
    await transform(tools, path, items=[c, d], operation="extend_to_meet")
    board = board_of(path)
    assert facts_of(board.item(c))["end"] == facts_of(board.item(d))["start"]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("arguments", "kind", "reason"),
    [
        ({"items": ["nope"], "operation": "merge"}, "not_found", None),
        ({"items": EDGES, "operation": "fillet"}, "invalid_argument", "missing_argument"),
        ({"items": EDGES[:2], "operation": "merge"}, "invalid_argument", "chain_not_closed"),
        ({"items": [uid("zone")], "operation": "add_cutout",
          "outline": square(60, 60, 5)}, "invalid_argument", "cutout_outside"),
        ({"items": [uid("zone")], "operation": "add_similar_zone",
          "outline": [{"x": 0, "y": 0}, {"x": 5, "y": 5}, {"x": 5, "y": 0}, {"x": 0, "y": 5}]},
         "plan_blocked", "result_self_intersecting"),
        ({"items": [EDGES[0], EDGES[2]], "operation": "extend_to_meet"},
         "invalid_argument", "parallel_lines"),
    ],
)  # fmt: skip
async def test_refusals(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], kind: str, reason: str | None
) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail("transform_board_shapes", board=str(path), **arguments)
    assert error["kind"] == kind
    assert error.get("reason") == reason
    assert path.read_bytes() == before


async def test_locked_items_are_refused(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    done = await tools.ok(
        "add_board_graphic", board=str(path), kind="polygon", points=square(5, 5, 5),
        layer="User.1", width=0.1, locked=True,
    )  # fmt: skip
    error = await tools.fail(
        "transform_board_shapes", board=str(path), items=[done["uuid"]], operation="offset",
        distance=1,
    )  # fmt: skip
    assert (error["kind"], error["reason"]) == ("plan_blocked", "locked_item")
