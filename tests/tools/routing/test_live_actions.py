# SPDX-License-Identifier: Apache-2.0
"""Rebuilding tuning patterns and filling some zones on an open board, through KiCad's actions.

``set_tuning_pattern`` ``rebuild_all`` and ``refill_zones`` with ``zone_uuids`` select the items,
run ``pcbnew.Generator.regenerateSelected`` or ``pcbnew.ZoneFiller.zoneFill`` and restore the
user's selection (docs/decision-log.md, 2026-12-19, P3). First against a pretend KiCad, for the
order of the requests and the refusals, then against a private KiCad 10.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.board import Board
from kipy.proto.board import board_types_pb2
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import base_commands_pb2 as base
from kipy.proto.common.commands import editor_commands_pb2 as commands

from open_kicad_mcp.kicad.board.actions import REGENERATE_SELECTED, ZONE_FILL
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools
from tests.kicad.test_ipc import FakeKiCad

from .boards import Maker
from .test_tracks import at

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")

NETS = ("SIG1", "USB_P", "USB_N", "GND")
LEFT = [at(2, 2), at(28, 2), at(28, 48), at(2, 48)]
RIGHT = [at(32, 2), at(58, 2), at(58, 48), at(32, 48)]


@dataclass
class Stale:
    """A board with two tuning patterns built to 30 mm, SIG1's target since changed to 26 mm,
    and two GND zones on B.Cu that are not filled."""

    board: Path
    ids: dict[str, str] = field(default_factory=dict[str, str])


async def stale_board(folder: Path) -> Stale:
    made = Maker(10, NETS)
    made.outline(0, 0, 60, 50)
    ids = {
        "SIG1": made.track("SIG1", (20, 25), (40, 25)),
        "USB_P": made.track("USB_P", (20, 10), (40, 10)),
        "USB_N": made.track("USB_N", (20, 40), (40, 40)),
        "GND": made.track("GND", (50, 45), (55, 45), layer="B.Cu"),
    }
    board = made.write(folder)
    tools = Tools(folder)
    for net in ("SIG1", "USB_P"):
        await tools.ok(
            "set_tuning_pattern",
            board=str(board),
            action="create",
            track=ids[net],
            target={"length": 30},
        )
    for name, outline in (("left", LEFT), ("right", RIGHT)):
        zone = await tools.ok(
            "add_zone",
            board=str(board),
            net="GND",
            layer="B.Cu",
            outline=outline,
            island_removal="never",
            refill=False,
        )
        ids[name] = zone["zone"]["uuid"]
    doc = parse(board.read_bytes())
    for gen in doc.root.find_all("generated"):
        net = gen.value_of("last_netname") or ""
        ids[f"gen:{net}"] = gen.value_of("uuid") or ""
        if net == "SIG1":
            gen.set_child("target_length", 26.0)
            gen.set_child("target_length_min", 25.9)
            gen.set_child("target_length_max", 26.1)
    for zone in doc.root.find_all("zone"):
        for filled in list(zone.find_all("filled_polygon")):
            zone.remove(filled)
    board.write_bytes(doc.to_bytes())
    return Stale(board, ids)


# A pretend KiCad ---------------------------------------------------------------------------------


@dataclass
class Editor:
    """What the pretend KiCad holds and what it was asked."""

    fake: FakeKiCad
    text: str
    after: Callable[[str], str] = lambda text: text
    version: tuple[int, str] = (10, "10.0.6")
    status: int = commands.RunActionStatus.RAS_OK
    selected: list[str] = field(default_factory=lambda: ["user-track"])
    ran: list[str] = field(default_factory=list[str])
    selections: list[list[str]] = field(default_factory=list[list[str]])

    def install(self) -> None:
        def unpack(request: Message, into: Any) -> Any:
            cast(ApiRequest, request).message.Unpack(into)
            return into

        def version(_: Message) -> Message:
            reply = base.GetVersionResponse()
            reply.version.major, reply.version.full_version = self.version
            return reply

        def snapshot(_: Message) -> Message:
            return commands.SavedDocumentResponse(contents=self.text)

        def selection(_: Message) -> Message:
            reply = commands.SelectionResponse()
            for kiid in self.selected:
                track = board_types_pb2.Track()
                track.id.value = kiid
                reply.items.add().Pack(track)
            return reply

        def clear(_: Message) -> Message:
            self.selected = []
            return Empty()

        def add(request: Message) -> Message:
            asked = unpack(request, commands.AddToSelection())
            self.selected += [i.value for i in asked.items]
            self.selections.append([i.value for i in asked.items])
            return selection(request)

        def run(request: Message) -> Message:
            asked = unpack(request, commands.RunAction())
            self.ran.append(asked.action)
            if self.status == commands.RunActionStatus.RAS_OK:
                self.text = self.after(self.text)
            return commands.RunActionResponse(status=self.status)  # pyright: ignore[reportArgumentType]

        self.fake.handlers |= {
            "GetVersion": version,
            "SaveDocumentToString": snapshot,
            "GetSelection": selection,
            "ClearSelection": clear,
            "AddToSelection": add,
            "RunAction": run,
        }


@pytest.fixture
def fake(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeKiCad]:
    board = short_dir / "board.kicad_pcb"
    board.write_text("x")
    server = FakeKiCad(short_dir / "s", board)
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(server.path))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{server.path}")
    yield server
    server.close()


async def pretend(fake: FakeKiCad, tmp_path: Path) -> tuple[Editor, Stale, Tools]:
    stale = await stale_board(tmp_path / "made")
    for item in stale.board.parent.glob("board.kicad_p*"):
        shutil.copyfile(item, fake.board.parent / item.name)
    editor = Editor(fake, fake.board.read_text())
    editor.install()
    return editor, stale, Tools(tmp_path, allowed_roots=(tmp_path, fake.board.parent))


async def rebuilt_text(stale: Stale, folder: Path) -> str:
    """The board after KiCad's rebuild: the file route's, with the generators' own UUIDs."""
    folder.mkdir()
    for item in stale.board.parent.glob("board.kicad_p*"):
        shutil.copyfile(item, folder / item.name)
    board = folder / stale.board.name
    await Tools(folder).ok("set_tuning_pattern", board=str(board), action="rebuild_all")
    doc = parse(board.read_bytes())
    for gen in doc.root.find_all("generated"):
        gen.set_child("uuid", stale.ids[f"gen:{gen.value_of('last_netname')}"])
    return doc.to_bytes().decode()


def fill(text: str, zone_uuid: str) -> str:
    doc = parse(text.encode())
    for zone in doc.root.find_all("zone"):
        if zone.value_of("uuid") == zone_uuid:
            zone.append(
                parse(
                    '(filled_polygon (layer "B.Cu") (pts (xy 3 3) (xy 27 3) (xy 27 47) (xy 3 47)))'
                ).root
            )
    return doc.to_bytes().decode()


def codes(body: dict[str, Any]) -> list[str]:
    return [w["code"] for w in body.get("warnings", [])]


async def test_rebuild_selects_runs_and_restores(fake: FakeKiCad, tmp_path: Path) -> None:
    editor, stale, tools = await pretend(fake, tmp_path)
    after = await rebuilt_text(stale, tmp_path / "rebuilt")
    editor.after = lambda _: after
    on_disk = fake.board.read_bytes()
    body = await tools.ok("set_tuning_pattern", board=str(fake.board), action="rebuild_all")
    gens = sorted([stale.ids["gen:SIG1"], stale.ids["gen:USB_P"]])
    assert editor.ran == [REGENERATE_SELECTED]
    assert sorted(editor.selections[0]) == gens
    assert editor.selections[-1] == ["user-track"]  # the user's selection is back
    assert editor.selected == ["user-track"]
    assert (body["source"], body["changed"]) == ("live", True)
    rows = {r["nets"][0]: r for r in body["rebuilt"]}
    assert rows["SIG1"]["uuid"] == stale.ids["gen:SIG1"]
    assert rows["SIG1"]["achieved_length"] == pytest.approx(26, abs=0.1)
    assert rows["USB_P"]["achieved_length"] == pytest.approx(30, abs=0.1)
    assert rows["SIG1"]["meander_count"] > 0
    assert {"kicad_drew_pattern", "redo_loses_pattern"} <= set(codes(body))
    assert fake.board.read_bytes() == on_disk


async def test_rebuild_that_changes_nothing_is_refused(fake: FakeKiCad, tmp_path: Path) -> None:
    editor, stale, tools = await pretend(fake, tmp_path)
    error = await tools.fail("set_tuning_pattern", board=str(fake.board), action="rebuild_all")
    assert (error["kind"], error["reason"]) == ("unsupported_capability", "rebuild_not_applied")
    assert error["not_rebuilt"] == [stale.ids["gen:SIG1"]]
    assert error["board_state"] == "unchanged"
    assert editor.selected == ["user-track"]

    editor.status = commands.RunActionStatus.RAS_INVALID
    error = await tools.fail("set_tuning_pattern", board=str(fake.board), action="rebuild_all")
    assert (error["kind"], error["kicad_response"]) == ("unsupported_capability", "RAS_INVALID")
    assert editor.selected == ["user-track"]

    error = await tools.fail(
        "set_tuning_pattern",
        board=str(fake.board),
        action="rebuild_all",
        expected_revision="sha256:0",
    )
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")


async def test_kicad_9_is_refused(fake: FakeKiCad, tmp_path: Path) -> None:
    editor, stale, tools = await pretend(fake, tmp_path)
    editor.version = (9, "9.0.6")
    error = await tools.fail("set_tuning_pattern", board=str(fake.board), action="rebuild_all")
    assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
    error = await tools.fail("refill_zones", board=str(fake.board), zone_uuids=[stale.ids["left"]])
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "zone_subset_refill")
    assert editor.ran == []
    assert "AddToSelection" not in fake.log


async def test_fill_some_zones(fake: FakeKiCad, tmp_path: Path) -> None:
    editor, stale, tools = await pretend(fake, tmp_path)
    left = stale.ids["left"]
    error = await tools.fail("refill_zones", board=str(fake.board), zone_uuids=[left])
    assert (error["kind"], error["reason"]) == ("unsupported_capability", "fill_not_applied")
    assert editor.ran == [ZONE_FILL]
    assert editor.selected == ["user-track"]

    editor.after = lambda text: fill(text, left)
    body = await tools.ok("refill_zones", board=str(fake.board), zone_uuids=[left])
    assert editor.ran == [ZONE_FILL, ZONE_FILL]
    assert editor.selections[-2] == [left]
    assert editor.selected == ["user-track"]
    assert (body["method"], body["zones_refilled"], body["saved"]) == ("ipc", 1, False)
    assert (body["source"], body["changed"]) == ("live", True)

    error = await tools.fail("refill_zones", board=str(fake.board), zone_uuids=[stale.ids["USB_N"]])
    assert error["reason"] == "not_a_zone"
    error = await tools.fail("refill_zones", board=str(fake.board), zone_uuids=["nothing"])
    assert error["kind"] == "not_found"
    assert len(editor.ran) == 2


# A private KiCad --------------------------------------------------------------------------------


@pytest.fixture
def _stale_sandbox(
    kicad_install: SandboxInstall, tmp_path: Path
) -> Iterator[tuple[KiCadSandbox, Stale]]:
    if not kicad_install.version.startswith("10."):
        pytest.skip("the actions were measured on KiCad 10")
    stale = asyncio.run(stale_board(tmp_path / "stale"))
    sandbox = KiCadSandbox(kicad_install, stale.board, start_timeout_s=120)
    try:
        sandbox.start()
        yield sandbox, stale
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()


@pytest.fixture
def opened(
    _stale_sandbox: tuple[KiCadSandbox, Stale], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Stale, Board]:
    """The stale board open in a private KiCad 10, and a client for checking it."""
    sandbox, stale = _stale_sandbox
    for name, value in sandbox.client_env.items():
        monkeypatch.setenv(name, value)
    from kipy import KiCad

    kicad = KiCad(socket_path=sandbox.endpoint, kicad_token="", timeout_ms=30000)
    deadline = time.monotonic() + 120
    while True:
        try:
            live = kicad.get_board()
            live.get_tracks()
            break
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    return sandbox.board, stale, live


def generators(live: Board) -> dict[str, Node]:
    return {
        g.value_of("last_netname") or "": g
        for g in parse(live.get_as_string().encode()).root.find_all("generated")
    }


@pytest.mark.kicad
async def test_rebuild_in_kicad(opened: tuple[Path, Stale, Board]) -> None:
    board, stale, live = opened
    data = board.read_bytes()
    tools = Tools(board.parent)
    before = await tools.ok("get_net_lengths", board=str(board), nets=["SIG1", "USB_P"])
    assert [n["total_length"] for n in before["nets"]] == pytest.approx([30, 30], abs=0.1)
    live.add_to_selection(cast(Any, live.get_items_by_id([stale_track(stale, "USB_N")])))
    body = await tools.ok("set_tuning_pattern", board=str(board), action="rebuild_all")
    assert (body["source"], body["changed"]) == ("live", True)
    rows = {r["nets"][0]: r for r in body["rebuilt"]}
    assert rows["SIG1"]["uuid"] == stale.ids["gen:SIG1"]
    assert rows["SIG1"]["achieved_length"] == pytest.approx(26, abs=0.1)
    assert rows["SIG1"]["status"] == "tuned"
    assert rows["USB_P"]["achieved_length"] == pytest.approx(30, abs=0.1)
    after = await tools.ok("get_net_lengths", board=str(board), nets=["SIG1"])
    assert after["nets"][0]["total_length"] == pytest.approx(26, abs=0.1)
    found = generators(live)
    assert found["SIG1"].value_of("uuid") == stale.ids["gen:SIG1"]
    assert {"kicad_drew_pattern", "redo_loses_pattern"} <= set(codes(body))
    assert [cast(Any, i).id.value for i in live.get_selection()] == [stale.ids["USB_N"]]
    # Nothing is stale now: a second rebuild leaves the copper as it is.
    again = await tools.ok("set_tuning_pattern", board=str(board), action="rebuild_all")
    assert again["changed"] is False, again
    assert board.read_bytes() == data


def stale_track(stale: Stale, net: str) -> Any:
    from kipy.proto.common.types import KIID

    return KIID(value=stale.ids[net])


@pytest.mark.kicad
async def test_fill_some_zones_in_kicad(opened: tuple[Path, Stale, Board]) -> None:
    board, stale, live = opened
    data = board.read_bytes()
    tools = Tools(board.parent)

    def filled() -> dict[str, bool]:
        return {
            z.id.value: any(len(v) for v in z.filled_polygons.values()) for z in live.get_zones()
        }

    assert filled() == {stale.ids["left"]: False, stale.ids["right"]: False}
    body = await tools.ok("refill_zones", board=str(board), zone_uuids=[stale.ids["left"]])
    assert (body["method"], body["zones_refilled"], body["changed"]) == ("ipc", 1, True)
    assert filled() == {stale.ids["left"]: True, stale.ids["right"]: False}
    assert live.get_selection() == []
    body = await tools.ok("refill_zones", board=str(board), zone_uuids=[stale.ids["left"]])
    assert body["changed"] is False
    assert board.read_bytes() == data
