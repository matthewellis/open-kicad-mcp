# SPDX-License-Identifier: Apache-2.0
"""Net classes of a project open in a pretend KiCad: live on 10.0.9 and later, else refused."""

from __future__ import annotations

import hashlib
import sys
from typing import Any

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.proto.common import ApiRequest, ApiStatusCode
from kipy.proto.common.commands import base_commands_pb2
from kipy.proto.common.commands import project_commands_pb2 as commands
from kipy.proto.common.types import base_types_pb2
from kipy.proto.common.types import project_settings_pb2 as messages

from open_kicad_mcp.kicad.netclasses_live import to_message, to_row
from tests.helpers import Tools
from tests.kicad.board_fakes import serve_board
from tests.kicad.test_ipc import LOST, FakeKiCad, fake

from .boards import f_r2

__all__ = ["fake"]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")

DEFAULT = {"name": "Default", "priority": 2147483647, "track_width": 0.2, "clearance": 0.2}
POWER = {
    "name": "Power",
    "priority": 0,
    "track_width": 0.5,
    "microvia_diameter": 0.35,
    "microvia_drill": 0.15,
    "line_style": 1,
}


class Classes:
    """The pretend KiCad's net classes; ``SetNetClasses`` merges as KiCad 10.0.9 does."""

    def __init__(self, fake: FakeKiCad, rows: list[dict[str, Any]]) -> None:
        self.rows = {row["name"]: to_message(row) for row in rows}
        self.sent: list[messages.NetClass] = []
        self.ignore: set[str] = set()
        fake.handlers["GetNetClasses"] = self.get
        fake.handlers["SetNetClasses"] = self.set

    def get(self, _: Message) -> Message:
        return commands.NetClassesResponse(net_classes=list(self.rows.values()))

    def set(self, request: Message) -> Message:
        asked = commands.SetNetClasses()
        assert isinstance(request, ApiRequest)
        request.message.Unpack(asked)
        assert asked.merge_mode == base_types_pb2.MMM_MERGE
        for row in asked.net_classes:
            self.sent.append(row)
            merged = messages.NetClass()
            merged.CopyFrom(self.rows.get(row.name, messages.NetClass(name=row.name)))
            merged.MergeFrom(row)
            for field in self.ignore:
                merged.board.ClearField(field)  # pyright: ignore[reportArgumentType]
            self.rows[row.name] = merged
        return Empty()


def hold(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int] = (10, 0, 9)
) -> tuple[Tools, Classes]:
    """Open F-R2 with classes Default and Power in ``fake``, which reports ``version``."""
    f_r2().write(fake.board.parent, "B", classes=[DEFAULT, POWER])
    serve_board(fake, monkeypatch, fake.board.read_text())
    reply = base_commands_pb2.GetVersionResponse()
    reply.version.major, reply.version.minor, reply.version.patch = version
    fake.handlers["GetVersion"] = lambda _: reply
    tools = Tools(fake.board.parent, allowed_roots=(fake.board.parent,))
    return tools, Classes(fake, [DEFAULT, POWER])


def digest(fake: FakeKiCad) -> str:
    return hashlib.sha256(fake.board.with_suffix(".kicad_pro").read_bytes()).hexdigest()


def test_rows_round_trip() -> None:
    row = {
        "name": "HS",
        "priority": 3,
        "clearance": 0.15,
        "track_width": 0.3,
        "via_diameter": 0.7,
        "via_drill": 0.35,
        "diff_pair_width": 0.2,
        "diff_pair_gap": 0.25,
        "diff_pair_via_gap": 0.3,
        "pcb_color": "rgba(0, 255, 0, 0.502)",
        "schematic_color": "rgb(255, 0, 0)",
        "wire_width": 12,
        "bus_width": 15,
        "tuning_profile": "HS50",
    }
    message = to_message(row)
    # Schematic widths go in units of 100 nm, as KiCad reports them.
    assert message.schematic.wire_width.value_nm == 12 * 254
    assert message.type == messages.NCT_EXPLICIT
    assert to_row(message) == row


async def test_create_live(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> None:
    tools, classes = hold(fake, monkeypatch)
    before = digest(fake)
    body = await tools.ok(
        "create_netclass",
        board=str(fake.board),
        name="HS",
        track_width=0.3,
        via_diameter=0.7,
        via_drill=0.35,
        pcb_color="#00FF00",
        schematic={"wire_width": 0.3048, "color": "#FF0000"},
    )
    assert (body["source"], body["created"], body["changed"]) == ("live", True, True)
    assert body["revision"].startswith("l1:")
    assert body["netclass"]["priority"] == 1
    assert body["netclass"]["via_diameter"] == 0.7
    # Microvias come from Default in the file: KiCad does not report them.
    assert body["netclass"]["microvia_drill"] == 0.1
    (sent,) = classes.sent
    assert (sent.name, sent.board.track_width.value_nm) == ("HS", 300000)
    assert sent.schematic.wire_width.value_nm == 12 * 254
    codes = [w["code"] for w in body["warnings"]]
    assert codes == ["project_unsaved_in_kicad", "netclass_change_not_undoable"]
    assert digest(fake) == before
    # The same request again changes nothing and sends nothing.
    again = await tools.ok("create_netclass", board=str(fake.board), name="HS", track_width=0.3)
    assert (again["changed"], again["revision"]) == (False, body["revision"])
    assert len(classes.sent) == 1


async def test_edit_keeps_what_kicad_does_not_report(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, classes = hold(fake, monkeypatch)
    body = await tools.ok("create_netclass", board=str(fake.board), name="Power", clearance=0.3)
    assert (body["created"], body["netclass"]["track_width"]) == (False, 0.5)
    assert (body["netclass"]["microvia_diameter"], body["netclass"]["inherits"]) == (
        0.35,
        ["via_diameter", "via_drill", "diff_pair_width", "diff_pair_gap", "diff_pair_via_gap"],
    )
    (sent,) = classes.sent
    assert sent.board.clearance.value_nm == 300000
    assert not sent.board.HasField("microvia_stack")


async def test_expected_revision_is_kicads(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, classes = hold(fake, monkeypatch)
    board = str(fake.board)
    error = await tools.fail("create_netclass", board=board, name="X", expected_revision="f1:0")
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    current = error["current_revision"]
    body = await tools.ok("create_netclass", board=board, name="X", expected_revision=current)
    assert body["changed"]
    assert len(classes.sent) == 1


@pytest.mark.parametrize(
    ("arguments", "detail"),
    [
        ({"nets": ["GND"]}, "cannot put nets in a class"),
        ({"microvia_drill": 0.1}, "microvia"),
        ({"schematic": {"line_style": "dash"}}, "line style"),
    ],
)
async def test_what_the_api_cannot_carry(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], detail: str
) -> None:
    tools, classes = hold(fake, monkeypatch)
    before = digest(fake)
    error = await tools.fail("create_netclass", board=str(fake.board), name="HS", **arguments)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert detail in error["message"]
    assert not classes.sent
    assert digest(fake) == before


@pytest.mark.parametrize(
    ("tool", "arguments", "detail"),
    [
        ("assign_net_to_class", {"net": "GND", "netclass": "Power"}, "cannot put nets"),
        ("assign_net_to_class", {"pattern": "D_*", "netclass": "Power"}, "cannot put nets"),
        ("set_net_color", {"net": "GND", "color": "#FF0000"}, "net colours"),
        ("set_tuning_profile", {"action": "delete", "name": "HS50"}, "tuning profiles"),
    ],
)
async def test_other_tools_stay_refused(
    fake: FakeKiCad,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    detail: str,
) -> None:
    tools, classes = hold(fake, monkeypatch)
    before = digest(fake)
    error = await tools.fail(tool, board=str(fake.board), **arguments)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert detail in error["message"]
    assert not classes.sent
    assert digest(fake) == before


@pytest.mark.parametrize("version", [(10, 0, 6), (10, 0, 8), (9, 0, 6)])
async def test_older_releases_refuse(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int]
) -> None:
    tools, classes = hold(fake, monkeypatch, version)
    error = await tools.fail("create_netclass", board=str(fake.board), name="HS")
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert (error["capability"], error["required_version"]) == ("ipc_netclasses", "10.0.9")
    assert error["detected"] == ".".join(map(str, version))
    assert "GetNetClasses" not in fake.log
    assert not classes.sent


async def test_readback_mismatch(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> None:
    tools, classes = hold(fake, monkeypatch)
    classes.ignore = {"clearance"}
    error = await tools.fail("create_netclass", board=str(fake.board), name="HS", clearance=0.3)
    assert error["kind"] == "readback_mismatch"
    assert "clearance" in error["details"][0]


async def test_lost_reply_is_uncertain(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OKM_IPC_TIMEOUT_S", "1")
    tools, _ = hold(fake, monkeypatch)
    fake.handlers["SetNetClasses"] = lambda _: LOST
    error = await tools.fail("create_netclass", board=str(fake.board), name="HS")
    assert (error["kind"], error["reason"]) == ("outcome_uncertain", "reply_lost")


async def test_unhandled_command(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> None:
    tools, _ = hold(fake, monkeypatch)
    fake.handlers["GetNetClasses"] = lambda _: ApiStatusCode.AS_UNHANDLED
    error = await tools.fail("create_netclass", board=str(fake.board), name="HS")
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_netclasses")


async def test_get_netclasses_warns(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> None:
    tools, _ = hold(fake, monkeypatch)
    body = await tools.ok("get_netclasses", board=str(fake.board))
    assert "unsaved_editor_changes_not_included" in [w["code"] for w in body["warnings"]]
