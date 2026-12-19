# SPDX-License-Identifier: Apache-2.0
"""set_board_view against a pretend KiCad, and refused without one."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.proto.board import board_commands_pb2 as board
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import editor_commands_pb2 as editor

from tests.helpers import Tools
from tests.kicad.board_fakes import live_board, serve_board
from tests.kicad.test_ipc import FakeKiCad, fake

from .inventory_board import write_inventory_board
from .test_board_kicad import live, major
from .test_board_tools import _fresh_latch, empty_board, tools

__all__ = ["_fresh_latch", "fake", "live", "live_board", "major", "tools"]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")


def _unpack(request: Message, into: Any) -> Any:
    cast(ApiRequest, request).message.Unpack(into)
    return into


class Editor:
    """The view state of a pretend PCB editor."""

    def __init__(self, fake: FakeKiCad) -> None:
        self.visible: list[int] = []
        self.active = 0
        self.appearance = board.BoardEditorAppearanceSettings()
        self.actions: list[str] = []
        self.selected: list[str] = []
        self.refreshed = 0
        self.known_actions = {
            "pcbnew.EditorControl.clearHighlight",
            "common.Control.zoomFitSelection",
        }
        h = fake.handlers
        h["SetVisibleLayers"] = self.set_visible
        h["GetVisibleLayers"] = lambda _: board.BoardLayers(layers=self.visible)  # pyright: ignore[reportArgumentType]
        h["SetActiveLayer"] = self.set_active
        h["GetActiveLayer"] = lambda _: board.BoardLayerResponse(layer=self.active)  # pyright: ignore[reportArgumentType]
        h["GetBoardEditorAppearanceSettings"] = lambda _: self.appearance
        h["SetBoardEditorAppearanceSettings"] = self.set_appearance
        h["RunAction"] = self.run
        h["RefreshEditor"] = self.refresh
        h["ClearSelection"] = self.clear
        h["AddToSelection"] = self.select

    def set_visible(self, request: Message) -> Message:
        self.visible = list(_unpack(request, board.SetVisibleLayers()).layers)
        return Empty()

    def set_active(self, request: Message) -> Message:
        self.active = _unpack(request, board.SetActiveLayer()).layer
        return Empty()

    def set_appearance(self, request: Message) -> Message:
        self.appearance = _unpack(request, board.SetBoardEditorAppearanceSettings()).settings
        return Empty()

    def run(self, request: Message) -> Message:
        name = _unpack(request, editor.RunAction()).action
        self.actions.append(name)
        known = name in self.known_actions
        status = editor.RunActionStatus.RAS_OK if known else editor.RunActionStatus.RAS_INVALID
        return editor.RunActionResponse(status=status)

    def refresh(self, _: Message) -> Message:
        self.refreshed += 1
        return Empty()

    def clear(self, _: Message) -> Message:
        self.selected = []
        return Empty()

    def select(self, request: Message) -> Message:
        self.selected += [i.value for i in _unpack(request, editor.AddToSelection()).items]
        return editor.SelectionResponse()


@pytest.fixture
def held(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> tuple[Tools, Editor, str]:
    folder = fake.board.parent
    path = write_inventory_board(folder / "src")
    fake.board.write_bytes(path.read_bytes())
    serve_board(fake, monkeypatch, fake.board.read_text())
    return Tools(folder), Editor(fake), str(fake.board)


async def test_live_view_settings(held: tuple[Tools, Editor, str]) -> None:
    tools, kicad, path = held
    before = Path(path).read_bytes()
    body = await tools.ok(
        "set_board_view",
        board=path,
        visible_layers=["F.Cu", "Edge.Cuts"],
        active_layer="B.Cu",
        flip_view=True,
        net_color_mode="ratsnest",
        ratsnest_display="visible_layers",
        highlight_nets=[],
        focus_items=["U1"],
        opacity={"zones": 0.5},
        layer_pair_presets=[{"top": "F.Cu", "bottom": "B.Cu"}],
        refresh=True,
    )
    assert body["source"] == "live"
    assert body["applied"] == [
        "visible_layers",
        "active_layer",
        "flip_view",
        "net_color_mode",
        "ratsnest_display",
        "highlight_nets",
        "focus_items",
        "refresh",
    ]
    assert body["stored"] == []
    assert {u["field"] for u in body["unsupported"]} == {"opacity", "layer_pair_presets"}
    assert {w["code"] for w in body["warnings"]} == {"run_action_unverified"}
    assert kicad.appearance.board_flip == board.BoardFlipMode.BFM_FLIPPED_X
    assert kicad.appearance.net_color_display == board.NetColorDisplayMode.NCDM_RATSNEST
    assert len(kicad.selected) == 1
    assert kicad.refreshed == 1
    assert kicad.actions == [
        "pcbnew.EditorControl.clearHighlight",
        "common.Control.zoomFitSelection",
    ]
    assert Path(path).read_bytes() == before  # view state is not design data


async def test_live_refusals(held: tuple[Tools, Editor, str]) -> None:
    tools, kicad, path = held
    error = await tools.fail("set_board_view", board=path, highlight_nets=["GND"])
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_highlight_nets")
    error = await tools.fail("set_board_view", board=path, visible_layers=["F.Cu", "In9.Cu"])
    assert error["kind"] == "invalid_argument"
    assert kicad.visible == []
    error = await tools.fail(
        "set_board_view", board=path, active_layer="B.Cu", focus_items=["NOPE"]
    )
    assert error["kind"] == "not_found"
    assert kicad.active == 0
    kicad.known_actions = set()
    body = await tools.ok("set_board_view", board=path, focus_items=["U1"], refresh=True)
    assert body["applied"] == ["refresh"]
    assert body["unsupported"] == [{"field": "focus_items", "capability": "ipc_focus_items"}]
    # KiCad rewrites the project file when it saves, so presets wait until it is closed.
    Path(path).with_suffix(".kicad_pro").write_text("{}")
    error = await tools.fail(
        "set_board_view",
        board=path,
        viewports=[{"name": "v", "x": 0, "y": 0, "width": 1, "height": 1}],
    )
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert Path(path).with_suffix(".kicad_pro").read_text() == "{}"


async def test_scn_inv_pcb_021_closed_board(tools: Tools, tmp_path: Path) -> None:
    path = str(empty_board(tmp_path))
    error = await tools.fail("set_board_view", board=path, active_layer="B.Cu")
    assert error["kind"] in ("kicad_unavailable", "wrong_document")
    top = {"name": "top", "layers": ["F.Cu"]}
    error = await tools.fail("set_board_view", board=path, layer_presets=[top])
    assert (error["kind"], error["what"]) == ("not_found", "project")
    error = await tools.fail(
        "set_board_view",
        board=path,
        layer_pair_presets=[{"top": "F.Cu", "bottom": "B.Cu"}],
    )
    assert (error["kind"], error["capability"]) == (
        "unsupported_capability",
        "prj_layer_pair_presets",
    )
    error = await tools.fail("set_board_view", board=path)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "empty_request")


async def test_presets_go_to_the_project_file(tools: Tools, tmp_path: Path) -> None:
    board_file = empty_board(tmp_path)
    project = board_file.with_suffix(".kicad_pro")
    kept = {"name": "mine", "layers": [2], "activeLayer": 2, "flipBoard": True}
    project.write_text(json.dumps({"board": {"layer_presets": [kept]}, "meta": {"version": 3}}))
    path = str(board_file)
    body = await tools.ok(
        "set_board_view",
        board=path,
        layer_presets=[
            {"name": "mine", "layers": ["Edge.Cuts", "F.Cu", "F.Cu"]},
            {"name": "top", "layers": ["F.Cu"]},
        ],
        viewports=[{"name": "corner", "x": 1.5, "y": -2, "width": 10, "height": 5}],
        layer_pair_presets=[{"top": "F.Cu", "bottom": "B.Cu"}],
    )
    assert body["source"] == "file"
    assert body["applied"] == []
    assert body["stored"] == ["layer_presets", "viewports"]
    assert body["unsupported"] == [
        {"field": "layer_pair_presets", "capability": "prj_layer_pair_presets"}
    ]
    saved = json.loads(project.read_text())
    assert saved["meta"] == {"version": 3}
    assert saved["board"]["layer_presets"] == [
        {"name": "mine", "layers": [0, 25], "activeLayer": 2, "flipBoard": True},
        {"name": "top", "layers": [0], "activeLayer": -2, "flipBoard": False},
    ]
    assert saved["board"]["viewports"] == [
        {"name": "corner", "x": 1500000.0, "y": -2000000.0, "w": 10000000.0, "h": 5000000.0}
    ]
    before = project.read_bytes()
    error = await tools.fail(
        "set_board_view", board=path, layer_presets=[{"name": "x", "layers": ["In1.Cu"]}]
    )
    assert error["kind"] == "invalid_argument"
    assert project.read_bytes() == before
    error = await tools.fail(
        "set_board_view",
        board=path,
        active_layer="B.Cu",
        layer_presets=[{"name": "mine", "layers": []}],
    )
    assert error["kind"] in ("kicad_unavailable", "wrong_document")
    assert project.read_bytes() == before


@pytest.mark.kicad
async def test_live_view_in_kicad(live: Tools, live_board: Path, major: int) -> None:
    board = str(live_board)
    body = await live.ok(
        "set_board_view",
        board=board,
        visible_layers=["F.Cu", "Edge.Cuts"],
        active_layer="B.Cu",
        flip_view=True,
        net_color_mode="ratsnest",
        ratsnest_display="visible_layers",
        highlight_nets=[],
        refresh=True,
    )
    print("APPLIED", body)  # noqa: T201
    assert body["applied"] == [
        "visible_layers",
        "active_layer",
        "flip_view",
        "net_color_mode",
        "ratsnest_display",
        "highlight_nets",
    ]
    # KiCad 10.0.6 has no handler for RefreshEditor.
    assert body["unsupported"] == [{"field": "refresh", "capability": "ipc_refresh_editor"}]
    line = await live.ok(
        "add_board_graphic",
        board=board,
        kind="line",
        start={"x": 1, "y": 1},
        end={"x": 5, "y": 1},
        layer="F.Cu",
    )
    focus = {"board": board, "focus_items": [line["uuid"]]}
    if major < 10:
        # Selecting a shape would leave KiCad 9 busy for good, so it is not tried.
        error = await live.fail("set_board_view", **focus)
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_focus_items")
    else:
        focused = await live.ok("set_board_view", **focus)
        assert focused["applied"] == ["focus_items"]
    back = await live.ok("set_board_view", board=board, flip_view=False, net_color_mode="all")
    assert back["applied"] == ["flip_view", "net_color_mode"]
