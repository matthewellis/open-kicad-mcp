# SPDX-License-Identifier: Apache-2.0
"""edit_board_net and add_net on a board open in a pretend KiCad."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from google.protobuf.message import Message
from kipy.proto.board import board_types_pb2
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import base_commands_pb2
from kipy.proto.common.commands import editor_commands_pb2 as commands

from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.sexpr import build
from tests.helpers import Tools
from tests.kicad.board_fakes import serve_board
from tests.kicad.test_ipc import FakeKiCad, fake

from .boards import Maker, f_r2
from .test_net_edit import apply

__all__ = ["fake"]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")

RENAME = {"action": "rename", "net": "N1", "new_name": "DATA"}


def hold(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, made: Maker, after: str | None = None
) -> tuple[Tools, list[Any]]:
    """Open ``made`` in ``fake``, which shows ``after`` once a commit went through.

    Returns the tools and the list that collects the items of every UpdateItems request.
    """
    made.write(fake.board.parent, "B")
    before = fake.board.read_text()
    serve_board(fake, monkeypatch, before)
    reply = base_commands_pb2.GetVersionResponse()
    reply.version.major, reply.version.minor, reply.version.patch = 10, 0, 6
    fake.handlers["GetVersion"] = lambda _: reply
    fake.handlers["SaveDocumentToString"] = lambda _: commands.SavedDocumentResponse(
        contents=after if after is not None and "Commit" in fake.log else before
    )
    sent: list[Any] = []
    answer = fake.handlers["UpdateItems"]

    def update(request: Message) -> object:
        asked = commands.UpdateItems()
        assert isinstance(request, ApiRequest)
        request.message.Unpack(asked)
        sent.extend(asked.items)
        return answer(request)

    fake.handlers["UpdateItems"] = update
    return Tools(fake.board.parent, allowed_roots=(fake.board.parent,)), sent


async def renamed_text(made: Maker, folder: Path, **args: Any) -> str:
    """The board as the file route leaves it: what KiCad should show after the same edit."""
    board = made.write(folder, "B")
    await apply(Tools(folder), board, **args)
    return board.read_text()


async def test_rename_sends_whole_footprints_in_one_commit(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    after = await renamed_text(f_r2(), tmp_path / "file", **RENAME)
    tools, sent = hold(fake, monkeypatch, f_r2(), after)
    saved = fake.board.read_bytes()
    plan = await tools.ok("edit_board_net", board=str(fake.board), **RENAME)
    assert (plan["source"], plan["plan"]["affected"]) == ("live", {"pad": 2})
    assert "BeginCommit" not in fake.log
    body = await apply(tools, fake.board, **RENAME)
    assert (body["source"], body["changed"], body["undo"]) == ("live", True, {"steps": 1})
    assert fake.log.count("BeginCommit") == fake.log.count("Commit") == 1
    # KiCad refuses a pad sent alone (ISC_INVALID_TYPE), so its footprint goes instead.
    footprints = []
    for packed in sent:
        footprint = board_types_pb2.FootprintInstance()
        assert packed.Unpack(footprint), packed.TypeName()
        footprints.append(footprint)
    nets: dict[str, list[str]] = {}
    for footprint in footprints:
        for item in footprint.definition.items:
            pad = board_types_pb2.Pad()
            if item.Unpack(pad):
                nets.setdefault(pad.net.name, []).append(pad.number)
    assert len(footprints) == 2
    assert nets["DATA"] == ["1", "1"]
    assert "N1" not in nets
    assert fake.board.read_bytes() == saved


async def test_kicad_that_changes_nothing_is_reported(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access, "SETTLE_S", 0.2)
    tools, _ = hold(fake, monkeypatch, f_r2())
    plan = await tools.ok("edit_board_net", board=str(fake.board), **RENAME)
    error = await tools.fail(
        "edit_board_net",
        board=str(fake.board),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
        **RENAME,
    )
    assert error["kind"] == "readback_mismatch"
    assert "Commit" in fake.log


async def test_net_table_board_is_refused_live(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, sent = hold(fake, monkeypatch, f_r2(9))
    for args in (RENAME, {"action": "merge", "net": "N1", "new_name": "GND"}):
        error = await tools.fail("edit_board_net", board=str(fake.board), **args)
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
        assert "net table" in error["message"]
    assert not sent
    assert "BeginCommit" not in fake.log


async def test_footprint_the_api_cannot_carry_is_refused_before_sending(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = f_r2()
    r1 = next(f for f in made.board.footprints() if "okm:R1" in (f.get(0) or ""))
    next(iter(r1.find_all("pad"))).append(build("property", "pad_prop_heatsink"))
    tools, sent = hold(fake, monkeypatch, made)
    error = await tools.fail("edit_board_net", board=str(fake.board), **RENAME)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "api_unrepresentable_item")
    assert not sent
    assert "BeginCommit" not in fake.log


@pytest.mark.parametrize("major", [9, 10])
async def test_add_net_live(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, major: int) -> None:
    tools, _ = hold(fake, monkeypatch, f_r2(major))
    error = await tools.fail("add_net", board=str(fake.board), net="VCC")
    if major == 10:
        # Closing the board would not help: a KiCad 10 board has no net table at all.
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "board_net_table")
        assert "update_pcb_from_schematic" in error["hint"]
    else:
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert "BeginCommit" not in fake.log


# Copper graphics carry nets too (closed boards) ----------------------------------------------


def with_copper_line(major: int) -> Maker:
    made = f_r2(major)
    made.add(
        "gr_line",
        build("start", 30, 30),
        build("end", 35, 30),
        build("stroke", build("width", 0.2), build("type", "solid")),
        build("layer", "F.Cu"),
        net="N1",
    )
    return made


@pytest.mark.parametrize("major", [9, 10])
async def test_copper_graphics_follow_the_net(tmp_path: Path, major: int) -> None:
    board = with_copper_line(major).write(tmp_path / "a", "B")
    tools = Tools(tmp_path)
    plan = await tools.ok("edit_board_net", board=str(board), **RENAME)
    assert plan["plan"]["affected"] == {"graphic": 1, "pad": 2}
    await apply(tools, board, **RENAME)
    shapes = (await tools.ok("list_nets", board=str(board)))["nets"]
    assert "N1" not in {row["name"] for row in shapes}
    text = board.read_text()
    assert '"N1"' not in text

    other = with_copper_line(major).write(tmp_path / "b", "B")
    await apply(tools, other, action="delete", net="N1")
    names = {row["name"] for row in (await tools.ok("list_nets", board=str(other)))["nets"]}
    assert "N1" not in names
    assert "gr_line" in other.read_text()  # the graphic stays, without a net
