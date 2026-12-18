# SPDX-License-Identifier: Apache-2.0
"""run_editor_action against a pretend KiCad, and against a private one."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from google.protobuf.message import Message
from kipy.proto.common import ApiRequest, ApiStatusCode
from kipy.proto.common.commands import base_commands_pb2 as base
from kipy.proto.common.commands import editor_commands_pb2 as commands

from open_kicad_mcp.kicad import actions
from open_kicad_mcp.kicad.sandbox import KiCadSandbox
from open_kicad_mcp.settings import load_settings
from tests.helpers import Tools
from tests.kicad.test_ipc import LOST, FakeKiCad

pytestmark = [
    pytest.mark.usefixtures("guard_user_kicad"),
    pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets"),
]

ZOOM = "common.Control.zoomFitScreen"


@pytest.fixture
def kicad(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeKiCad]:
    board = short_dir / "B.kicad_pcb"
    board.write_text("(kicad_pcb)")
    fake = FakeKiCad(short_dir / "s", board)
    ran: list[str] = []

    def version(_: Message) -> Message:
        reply = base.GetVersionResponse()
        reply.version.major, reply.version.full_version = 10, "10.0.6"
        return reply

    def run(request: Message) -> Message:
        asked = commands.RunAction()
        cast(ApiRequest, request).message.Unpack(asked)
        ran.append(asked.action)
        return commands.RunActionResponse(status=commands.RunActionStatus.RAS_OK)

    fake.handlers |= {"GetVersion": version, "RunAction": run}
    fake.ran = ran  # type: ignore[attr-defined]
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(fake.path))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{fake.path}")
    monkeypatch.delenv(actions.ALLOWLIST_VARIABLE, raising=False)
    yield fake
    fake.close()


async def test_scn_sc_inv_prj_020_allowlist(
    kicad: FakeKiCad, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, board = Tools(short_dir), str(kicad.board)
    before = kicad.board.read_bytes()
    body = await tools.ok("run_editor_action", board=board, action=ZOOM)
    assert (body["kicad_response"], body["outcome"]["status"]) == ("RAS_OK", "uncertain")
    error = await tools.fail("run_editor_action", board=board, action="pcbnew.Cleanup.deleteAll")
    assert (error["kind"], error["reason"]) == ("not_permitted", "action_denied")
    error = await tools.fail("run_editor_action", board=board, action="common.Control.zoomCenter")
    assert error["reason"] == "action_not_allowlisted"
    monkeypatch.setenv(actions.ALLOWLIST_VARIABLE, "pcbnew.InteractiveEdit.doDelete")
    error = await tools.fail(
        "run_editor_action", board=board, action="pcbnew.InteractiveEdit.doDelete"
    )
    assert error["reason"] == "action_denied"
    monkeypatch.setenv(actions.ALLOWLIST_VARIABLE, "common.Control.zoom*")
    await tools.ok("run_editor_action", board=board, action="common.Control.zoomCenter")
    error = await tools.fail("run_editor_action", board=board, action="pcbnew.Control.flipBoard")
    assert error["reason"] == "action_not_allowlisted"
    assert kicad.ran == [ZOOM, "common.Control.zoomCenter"]  # type: ignore[attr-defined]
    assert kicad.board.read_bytes() == before


@pytest.mark.parametrize(
    "action",
    [
        "pcbnew.EditorControl.boardSetup",  # a dialog
        "common.Control.showPreferences",
        "pcbnew.EditorControl.saveCopy",
        "common.Control.quit",
        "pcbnew.InteractiveEdit.flip",  # flips the selected items, not the view
        "pcbnew.ZoneFiller.zoneFillAll",
        "common.Control.zoomFitScreen ",  # not the exact name
    ],
)
def test_nothing_but_view_actions_can_be_allowed(action: str) -> None:
    with pytest.raises(Exception, match="view-only"):
        actions.check_action(action, 10, {actions.ALLOWLIST_VARIABLE: f"{action},*"})


def test_a_project_config_cannot_widen_the_allowlist(tmp_path: Path) -> None:
    (tmp_path / "open-kicad-mcp.toml").write_text(
        'run_action_allowlist = ["common.Control.zoomCenter"]\n'
        'OKM_RUN_ACTION_ALLOWLIST = "common.Control.zoomCenter"\n'
    )
    settings = load_settings(env={}, cwd=tmp_path)
    assert any("run_action_allowlist" in w for w in settings.warnings)
    assert actions.allowlist({}) == actions.DEFAULT_ALLOWLIST
    with pytest.raises(Exception, match="not in the allowlist"):
        actions.check_action("common.Control.zoomCenter", 10, {})


async def test_kicad_replies(
    kicad: FakeKiCad, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, board = Tools(short_dir), str(kicad.board)
    kicad.handlers["RunAction"] = lambda _: commands.RunActionResponse(
        status=commands.RunActionStatus.RAS_INVALID
    )
    error = await tools.fail("run_editor_action", board=board, action=ZOOM)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "unknown_action")
    kicad.handlers["RunAction"] = lambda _: ApiStatusCode.AS_UNHANDLED
    error = await tools.fail("run_editor_action", board=board, action=ZOOM)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_run_action")
    kicad.handlers["RunAction"] = lambda _: LOST
    error = await tools.fail("run_editor_action", board=board, action=ZOOM, timeout_seconds=1)
    assert error["kind"] == "outcome_uncertain"
    other = short_dir / "other.kicad_pcb"
    other.write_text("(kicad_pcb)")
    error = await tools.fail("run_editor_action", board=str(other), action=ZOOM)
    assert error["kind"] == "wrong_document"


@pytest.mark.kicad
async def test_live_view_actions(kicad_sandbox: KiCadSandbox, tmp_path: Path) -> None:
    board = kicad_sandbox.board
    tools = Tools(tmp_path, allowed_roots=(tmp_path, board.parent))
    before = board.read_bytes()
    for action in (ZOOM, "pcbnew.EditorControl.clearHighlight", "common.Control.zoomRedraw"):
        body = await tools.ok("run_editor_action", board=str(board), action=action)
        assert body["kicad_response"] == "RAS_OK"
    error = await tools.fail("run_editor_action", board=str(board), action="common.Control.quit")
    assert error["reason"] == "action_denied"
    # KiCad still answers, and the board was not touched.
    await tools.ok("get_editor_state")
    assert board.read_bytes() == before
