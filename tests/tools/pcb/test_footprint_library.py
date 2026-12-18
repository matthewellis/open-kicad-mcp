# SPDX-License-Identifier: Apache-2.0
"""Exchanging footprints and updating them from the library, on closed boards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access, exchange
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .test_footprint_tools import change, divider, footprint, refused, stored
from .test_placed_pads import unroute

RESISTOR = "okm_fixture:R_0805"


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return divider(tmp_path, request.param)


def library(board: str, name: str = "R_0805") -> Path:
    return Path(board).parent / "okm_fixture.pretty" / f"{name}.kicad_mod"


def variant(board: str, name: str, *edits: tuple[str, str]) -> None:
    """Another library footprint, made from the resistor."""
    text = library(board).read_text("utf-8").replace("R_0805", name, 1)
    for old, new in edits:
        assert old in text
        text = text.replace(old, new)
    library(board, name).write_text(text, "utf-8")


async def pads(tools: Tools, board: str, reference: str) -> dict[str, dict[str, Any]]:
    found = await tools.ok("get_footprint_pads", board=board, reference=reference)
    return {p["number"]: p for p in found["pads"]}


async def test_scn_pcb_037_replace_footprint(tools: Tools, board: str) -> None:
    text = library(board).read_text("utf-8")
    moved = text.replace("(at -1 0)", "(at -1.4 0)")
    before = await tools.ok("get_footprint_properties", board=board, reference="R1")
    nets = {n: p["net"] for n, p in (await pads(tools, board, "R1")).items()}
    assert moved != text, text
    library(board, "R_big").write_text(moved.replace("R_0805", "R_big", 1), "utf-8")

    arguments = {"reference": "R1", "footprint": "R_big"}
    error = await refused(tools, board, "replace_footprint", **arguments)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "routed_pad_moved")
    plan = await tools.ok("replace_footprint", board=board, **arguments, dry_run=True)
    assert [i["pad"] for i in plan["routed_pad_issues"]] == ["1"]
    assert plan["changed"] is None

    body = await tools.ok(
        "replace_footprint", board=board, **arguments, value="47k", allow_routed_pad_changes=True
    )
    assert (body["old_footprint"], body["footprint"]) == (RESISTOR, "okm_fixture:R_big")
    assert {p["status"] for p in body["pad_map"]} == {"kept"}
    assert body["uuid"] == before["uuid"]
    assert body["uuid_changed"] is False
    after = await tools.ok("get_footprint_properties", board=board, reference="R1")
    assert after["value"] == "47k"
    for name in ("x", "y", "rotation", "layer", "locked", "symbol_path", "attributes"):
        assert after[name] == before[name], name
    assert {n: p["net"] for n, p in (await pads(tools, board, "R1")).items()} == nets
    again = await tools.ok("replace_footprint", board=board, **arguments)
    assert again["changed"] is False


async def test_replace_reports_new_and_removed_pads(tools: Tools, board: str) -> None:
    change(board, unroute)
    variant(board, "R_odd", ('(pad "2"', '(pad "3"'))
    body = await tools.ok("replace_footprint", board=board, reference="R1", footprint="R_odd")
    found = {p["number"]: p["status"] for p in body["pad_map"]}
    assert found == {"1": "kept", "3": "new_unconnected", "2": "removed"}
    assert (await pads(tools, board, "R1"))["3"]["net"] == ""


async def test_replace_keeps_the_side(tools: Tools, board: str) -> None:
    change(board, unroute)
    variant(board, "R_same")
    await tools.ok("flip_footprint", board=board, reference="R1", layer="B.Cu")
    await tools.ok("rotate_footprint", board=board, reference="R1", rotation=30)
    before = await pads(tools, board, "R1")
    body = await tools.ok("replace_footprint", board=board, reference="R1", footprint="R_same")
    assert body["routed_pad_issues"] == []
    assert await pads(tools, board, "R1") == before
    info = await tools.ok("get_footprint_properties", board=board, reference="R1")
    assert (info["layer"], info["rotation"]) == ("B.Cu", 30)


async def test_scn_pcb_051_update_from_library(tools: Tools, board: str) -> None:
    update = "update_footprints_from_library"
    await tools.ok("edit_placed_pad", board=board, reference="R1", pad="1", zone_connection="solid")
    plan = await tools.ok(update, board=board, references=["R1"])
    assert (plan["status"], plan["changed"]) == ("ready", None)
    assert plan["changes"][0]["changed_domains"] == ["pads"]
    assert plan["diagnostics"] == []
    saved = Path(board).read_bytes()
    error = await refused(
        tools, board, update, references=["R1"], dry_run=False, expected_plan_revision="p1:x"
    )
    assert (error["kind"], error["reason"]) == ("stale_target", "stale_plan_revision")
    await tools.ok("move_footprint", board=board, reference="J1", x=100, y=100)
    apply = {"references": ["R1"], "dry_run": False}
    error = await refused(
        tools, board, update, **apply, expected_plan_revision=plan["plan_revision"]
    )
    assert error["kind"] == "stale_target"
    Path(board).write_bytes(saved)
    before = await tools.ok("get_footprint_properties", board=board, reference="R1")
    body = await tools.ok(
        update, board=board, **apply, expected_plan_revision=plan["plan_revision"]
    )
    assert (body["status"], body["changed"]) == ("applied", True)
    assert body["coverage"]["changed"] == {"planned": 1, "applied": 1}
    after = await tools.ok("get_footprint_properties", board=board, reference="R1")
    assert {k: v for k, v in after.items() if k != "revision"} == {
        k: v for k, v in before.items() if k != "revision"
    }
    plan = await tools.ok(update, board=board, references=["R1"])
    assert (plan["status"], plan["coverage"]["unchanged"]["planned"]) == ("noop", 1)


async def test_a_placed_footprint_is_up_to_date(tools: Tools, board: str) -> None:
    place = {"footprint": RESISTOR, "x": 140, "y": 90, "rotation": 30}
    await tools.ok("place_footprint", board=board, reference="R8", **place)
    await tools.ok("place_footprint", board=board, reference="R9", **place, layer="B.Cu")
    plan = await tools.ok("update_footprints_from_library", board=board, references=["R8", "R9"])
    assert (plan["status"], plan["changes"]) == ("noop", [])


async def test_update_stops_at_routed_and_locked_pads(tools: Tools, board: str) -> None:
    update = "update_footprints_from_library"
    text = library(board).read_text("utf-8").replace('(pad "2"', '(pad "7"')
    library(board).write_text(text, "utf-8")
    plan = await tools.ok(update, board=board, references=["R1"])
    assert plan["status"] == "conflict"
    assert [d["code"] for d in plan["diagnostics"]] == ["routed_pad_removed"]
    assert plan["changes"][0]["pads_removed"] == ["2"]
    assert plan["changes"][0]["nets_dropped"]
    error = await refused(
        tools, board, update, references=["R1"], dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )  # fmt: skip
    assert (error["kind"], error["reason"]) == ("plan_blocked", "routed_pad_removed")
    await tools.ok("edit_footprint", board=board, reference="R1", locked=True)
    plan = await tools.ok(update, board=board, references=["R1"], allow_routed_pad_changes=True)
    assert [d["code"] for d in plan["diagnostics"]] == ["locked_item"]


async def test_update_diagnostics(tools: Tools, board: str) -> None:
    def unlink(root: Any) -> None:
        footprint(root, "R2").set(0, "")
        footprint(root, "J1").set(0, "nowhere:J")

    change(board, unlink)
    plan = await tools.ok("update_footprints_from_library", board=board, library_ids=["x"])
    assert [d["code"] for d in plan["diagnostics"]] == ["invalid_library_id"]
    plan = await tools.ok(
        "update_footprints_from_library", board=board, references=["R2", "J1", "X9"]
    )
    assert {d["code"] for d in plan["diagnostics"]} == {
        "unlinked_footprint",
        "footprint_library_resolution_failed",
        "reference_not_found",
    }
    assert plan["coverage"]["skipped_unlinked"]["planned"] == 1
    assert stored(board, "R2") is not None
    error = await tools.fail("update_footprints_from_library", board=board, dry_run=False)
    assert error["field"] == "expected_plan_revision"


_REST = '(stroke (width 0.1) (type solid)) (layer "F.Fab")'
_ARC = "(fp_arc (start {}) (mid -0.5 1.75) (end {}) " + _REST + ")"
_ZONE = (
    "(zone (layers {}) (keepout (tracks not_allowed)) (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))"
)
_PAD = (
    '(pad "1" smd custom (at 0 0) (size 0.2 0.2) (layers {}) (options (anchor circle))'
    " (primitives (gr_rect (start {}) (end {}) (width 0){})))"
)


@pytest.mark.parametrize(
    ("ours", "kicads"),
    [
        (
            f"(fp_rect (start -2 -1) (end 2 1) {_REST} (fill no))",
            f"(fp_poly (pts (xy 2 1) (xy 2.000001 -1) (xy -2 -1) (xy -2 0.999999)) {_REST})",
        ),
        (_ARC.format("-0.85 1.4", "-0.85 2.1"), _ARC.format("-0.850001 2.1", "-0.85 1.4")),
        (_ZONE.format('"*.Cu"'), _ZONE.format('"F.Cu" "B.Cu"')),
        (
            _PAD.format('"*.Cu"', "-1 0.5", "1 -0.5", ""),
            _PAD.format('"F&B.Cu"', "-1 -0.5", "1 0.5", " (fill no)"),
        ),
    ],
)
def test_what_kicad_rewrites_is_no_change(ours: str, kicads: str) -> None:
    def same(a: str, b: str) -> bool:
        one, two = (parse(f'(footprint "a:b" (layer "F.Cu") (at 0 0) {t})').root for t in (a, b))
        return exchange.same_library_part(one, two, ["F.Cu", "B.Cu"])

    assert same(ours, kicads)
    assert same(kicads, ours)
    moved = kicads.replace("2.1", "2.2").replace("xy 2 1", "xy 2 1.1").replace("xy 1 1", "xy 1 2")
    moved = moved.replace("1 0.5", "1 0.6")
    assert moved != kicads
    assert not same(ours, moved)


def test_a_rounded_rectangle_is_not_a_polygon() -> None:
    rect = f"(fp_rect (start -2 -1) (end 2 1) (radius 0.5) {_REST} (fill no))"
    poly = f"(fp_poly (pts (xy 2 1) (xy 2 -1) (xy -2 -1) (xy -2 1)) {_REST})"
    one, two = (parse(f'(footprint "a:b" (layer "F.Cu") (at 0 0) {t})').root for t in (rect, poly))
    assert not exchange.same_library_part(one, two, ["F.Cu", "B.Cu"])
