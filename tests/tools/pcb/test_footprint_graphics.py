# SPDX-License-Identifier: Apache-2.0
"""The graphics and 3D models of placed footprints, on closed boards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools

from .test_footprint_tools import change, divider, footprint, refused, stored

POLY = "aaaaaaaa-0000-4000-8000-000000000001"
CURVED = "aaaaaaaa-0000-4000-8000-000000000002"
MODEL = "${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.wrl"


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


def _polygons(root: Node) -> None:
    r1 = footprint(root, "R1")
    pad = r1.find("pad")
    assert pad is not None
    for text in (
        (
            f"(fp_poly (pts (xy -1 -1) (xy 1 -1) (xy 1 1) (xy -1 1)) (stroke (width 0.05) "
            f'(type solid)) (fill no) (layer "F.CrtYd") (uuid "{POLY}"))'
        ),
        (
            "(fp_poly (pts (xy 0 0) (xy 1 0) (arc (start 1 0) (mid 1.5 0.5) (end 1 1))) "
            f'(stroke (width 0.1) (type solid)) (fill yes) (layer "F.SilkS") (uuid "{CURVED}"))'
        ),
    ):
        r1.insert_before(pad, parse(text).root)


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    path = divider(tmp_path, request.param)
    change(path, _polygons)
    return path


async def test_scn_pcb_049_footprint_graphics(tools: Tools, board: str) -> None:
    listed = await tools.ok("list_placed_footprint_graphics", board=board, reference="R1")
    found = {g["uuid"]: g for g in listed["graphics"]}
    assert listed["count"] == 3
    assert listed["source"] == "saved_file"
    poly = found[POLY]
    assert (poly["kind"], poly["editable"], poly["outline_count"], poly["hole_count"]) == (
        "poly",
        True,
        1,
        0,
    )
    assert poly["points"][2] == {"x": 1, "y": 1}
    assert poly["fill"] is False
    assert found[CURVED]["editable"] is False
    assert found[CURVED]["fill"] is True
    rect = next(g for g in listed["graphics"] if g["kind"] == "rect")
    assert (rect["start"], rect["editable"], rect["width"]) == ({"x": -1.8, "y": -1.2}, False, 0.05)
    only = await tools.ok(
        "list_placed_footprint_graphics", board=board, reference="R1", layer="F.SilkS"
    )
    assert [g["uuid"] for g in only["graphics"]] == [CURVED]

    edit = "edit_placed_footprint_graphic"
    points = [{"x": -2, "y": -1}, {"x": 2, "y": -1}, {"x": 2, "y": 1}, {"x": -2, "y": 1}]
    body = await tools.ok(edit, board=board, reference="R1", graphic_uuid=POLY, points=points)
    assert (body["kind"], body["points"], body["changed"]) == ("poly", points, True)
    again = await tools.ok("list_placed_footprint_graphics", board=board, reference="R1")
    after = next(g for g in again["graphics"] if g["uuid"] == POLY)
    assert (after["layer"], after["width"], after["fill"]) == ("F.CrtYd", 0.05, False)

    error = await refused(tools, board, edit, reference="R1", graphic_uuid=CURVED, points=points)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "not_editable_polygon")
    error = await refused(tools, board, edit, reference="R1", graphic_uuid=POLY, points=points[:2])
    assert error["kind"] == "invalid_argument"
    error = await refused(tools, board, edit, reference="R1", graphic_uuid="nope", points=points)
    assert error["kind"] == "not_found"


async def test_a_locked_footprint_keeps_its_graphics(tools: Tools, board: str) -> None:
    await tools.ok("edit_footprint", board=board, reference="R1", locked=True)
    points = [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 0, "y": 1}]
    error = await refused(
        tools,
        board,
        "edit_placed_footprint_graphic",
        reference="R1",
        graphic_uuid=POLY,
        points=points,
    )
    assert error["kind"] == "plan_blocked"


async def models(tools: Tools, board: str, **target: Any) -> list[dict[str, Any]]:
    found = await tools.ok("set_placed_footprint_models", board=board, mode="inspect", **target)
    return found["items"]


async def test_scn_pcb_050_models(tools: Tools, board: str) -> None:
    tool = "set_placed_footprint_models"
    first = (await models(tools, board, reference="R1"))[0]
    assert first["model_count"] == 0
    revision = first["models_revision"]
    model = {"path": MODEL, "offset": {"x": 0, "y": 0, "z": 0.1}, "opacity": 0.5}
    error = await refused(
        tools, board, tool, reference="R1", mode="append", model=model,
        expected_models_revision="m1:stale",
    )  # fmt: skip
    assert error["kind"] == "stale_target"
    body = await tools.ok(
        tool,
        board=board,
        reference="R1",
        mode="append",
        model=model,
        expected_models_revision=revision,
    )
    item = body["items"][0]
    assert (item["result"], item["model_count"]) == ("added", 1)
    assert item["models_revision"] != revision
    assert item["models"][0]["offset"] == {"x": 0, "y": 0, "z": 0.1}
    assert item["models"][0]["opacity"] == 0.5
    assert item["models"][0]["visible"] is True
    assert stored(board, "R1").find("model") is not None

    every = await tools.ok(tool, board=board, references=["*"], mode="upsert", model=model)
    assert {i["reference"]: i["result"] for i in every["items"]} == {
        "R1": "unchanged",
        "R2": "added",
        "J1": "added",
    }
    again = await tools.ok(tool, board=board, references=["*"], mode="upsert", model=model)
    assert {i["result"] for i in again["items"]} == {"unchanged"}
    assert again["changed"] is False


async def test_models_by_index(tools: Tools, board: str) -> None:
    tool = "set_placed_footprint_models"
    for path in ("a.step", "b.step"):
        revision = (await models(tools, board, reference="R1"))[0]["models_revision"]
        await tools.ok(
            tool, board=board, reference="R1", mode="append", model={"path": path},
            expected_models_revision=revision,
        )  # fmt: skip
    revision = (await models(tools, board, reference="R1"))[0]["models_revision"]
    body = await tools.ok(
        tool, board=board, reference="R1", mode="replace", model_index=0,
        model={"path": "c.step", "visible": False}, expected_models_revision=revision,
    )  # fmt: skip
    found = body["items"][0]["models"]
    assert [(m["path"], m["visible"]) for m in found] == [("c.step", False), ("b.step", True)]
    assert "model_file_not_found" in [w["code"] for w in body["warnings"]]
    revision = body["items"][0]["models_revision"]
    body = await tools.ok(
        tool, board=board, reference="R1", mode="remove", model_index=1,
        expected_models_revision=revision,
    )  # fmt: skip
    assert [m["path"] for m in body["items"][0]["models"]] == ["c.step"]
    error = await refused(
        tools, board, tool, reference="R1", mode="remove", model_index=4,
        expected_models_revision=body["items"][0]["models_revision"],
    )  # fmt: skip
    assert error["kind"] == "invalid_argument"


@pytest.mark.parametrize(
    "arguments",
    [
        {"references": ["R1", "R2"], "mode": "remove", "model_index": 0},
        {"reference": "R1", "mode": "remove", "expected_models_revision": "x"},
        {"reference": "R1", "mode": "append", "model": {"path": "a.step"}},
        {"reference": "R1", "mode": "upsert"},
        {"reference": "R1", "mode": "upsert", "model": {"path": ""}},
        {"reference": "R1", "mode": "upsert", "model": {"path": "a", "opacity": 2}},
        {"reference": "R1", "mode": "upsert", "model": {"path": "a", "scale": {"x": 0}}},
    ],
)
async def test_models_refusals(tools: Tools, board: str, arguments: dict[str, Any]) -> None:
    error = await refused(tools, board, "set_placed_footprint_models", **arguments)
    assert error["kind"] == "invalid_argument"
