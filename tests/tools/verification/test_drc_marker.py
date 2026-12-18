# SPDX-License-Identifier: Apache-2.0
"""inject_drc_marker: a marker in a private KiCad's PCB editor."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .fixtures import write_pair_project

TOOL = "inject_drc_marker"


@pytest.mark.parametrize(
    "extra",
    [
        {"message": ""},
        {"message": "x" * 501},
        {"items": [{"uuid": "a"}, {"uuid": "b"}, {"uuid": "c"}]},
        {"items": [{"uuid": "a", "reference": "R1"}]},
        {"items": [{"uuid": "a", "pad": "1"}]},
        {"items": [{}]},
        {"severity": "info"},
    ],
)
async def test_bad_arguments(tmp_path: Path, extra: dict[str, object]) -> None:
    project = write_divider_project(tmp_path / "p")
    tools = Tools(tmp_path)
    error = await tools.fail(TOOL, **{"board": str(project.board), "message": "m", **extra})
    assert error["kind"] == "invalid_argument"


async def test_a_closed_board_gets_no_marker(tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p")
    before = project.board.read_bytes()
    error = await Tools(tmp_path).fail(TOOL, board=str(project.board), message="m")
    assert error["kind"] in ("kicad_unavailable", "wrong_document")
    assert project.board.read_bytes() == before


@pytest.mark.kicad
async def test_scn_sc_inv_ver_008(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    major = int(kicad_install.version.split(".")[0])
    project = write_pair_project(tmp_path / "p", major=major)
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    sandbox = KiCadSandbox(kicad_install, project.board)
    try:
        try:
            sandbox.start()
        except SandboxUnavailable as exc:
            pytest.skip(str(exc))
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        ipc = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
        assert (await ipc.ping(30)).responsive
        await ipc.close()
        tools = Tools(tmp_path, allowed_roots=(tmp_path, sandbox.project_dir))
        board = str(sandbox.board)
        on_disk = sandbox.board.read_bytes()
        arguments = {"board": board, "message": "check this via", "position": {"x": 10, "y": 10}}
        if major < 10:
            error = await tools.fail(TOOL, **arguments)
            assert error["kind"] == "unsupported_capability"
            assert error["capability"] == "ipc_inject_drc_error"
            return
        result = await tools.ok(TOOL, **arguments)
        assert result["changed"] is True
        assert result["marker"]["severity"] == "warning"
        assert result["marker"]["position"] == {"x": 10, "y": 10}
        assert result["marker"]["uuid"]
        assert result["persisted"] is False
        assert result["listed"] in (True, None)  # 10.0.6 does not list markers over IPC
        assert sandbox.board.read_bytes() == on_disk

        on_pad = await tools.ok(
            TOOL,
            board=board,
            message="look at this pad",
            severity="error",
            items=[{"reference": "R1", "pad": "1"}],
        )
        assert on_pad["marker"]["position"] == {"x": 119.0, "y": 100.0}
        assert len(on_pad["items"]) == 1
        assert on_pad["items"][0]
        error = await tools.fail(TOOL, board=board, message="m", items=[{"reference": "R9"}])
        assert error["kind"] == "not_found"
        error = await tools.fail(TOOL, board=board, message="m")
        assert error["kind"] == "invalid_argument"
        assert error["reason"] == "no_position"
    finally:
        sandbox.stop()
