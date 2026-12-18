# SPDX-License-Identifier: Apache-2.0
"""Saving through a private KiCad that has the demo board open."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from tests.helpers import Tools

from .demo import without_state, write_demo

pytestmark = pytest.mark.kicad


@pytest.fixture
def live(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[KiCadSandbox]:
    """A KiCad of its own, with a board in the KiCad 9 format."""
    sandbox = KiCadSandbox(kicad_install, write_demo(tmp_path / "demo", major=9).board)
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        yield sandbox
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()


async def add_text(tools: Tools, board: Path, text: str) -> None:
    await tools.ok("add_board_text", board=str(board), text=text, x=20, y=20, layer="F.Cu")


async def until_ready(tools: Tools, board: Path) -> None:
    """KiCad answers "not ready" while it loads the board."""
    status: object = None
    for _ in range(120):
        status = await tools.ok("get_kicad_status", board=str(board))
        if status["board_check"]["open_in_kicad"] and status["open_documents"]:
            return
        await asyncio.sleep(0.25)
    pytest.fail(f"KiCad did not load the board: {status}")


async def test_scn_sc_prj_012_013_015_and_017(live: KiCadSandbox, tmp_path: Path) -> None:
    board, folder = live.board, live.project_dir
    tools = Tools(tmp_path, allowed_roots=(tmp_path, folder), kicad_cli=str(live.install.cli))
    ten = live.install.version.startswith("10.")
    original = board.read_bytes()
    args: dict[str, Any] = {"board": str(board)}

    await until_ready(tools, board)

    # 015: KiCad 10 would write its own format.
    if ten:
        error = await tools.fail("save_board", **args)
        assert (error["kind"], error["reasons"]) == ("plan_blocked", ["format_upgrade_required"])
        assert board.read_bytes() == original

    # 017: a copy holds what is only in KiCad's memory.
    await add_text(tools, board, "LIVE ONLY")
    copy = tmp_path / "out/copy.kicad_pcb"
    saved = await tools.ok(
        "save_board_as",
        **args,
        output=str(copy),
        include_project=True,
        allow_format_upgrade=True,
    )
    assert saved["source"] == "live"
    assert b"LIVE ONLY" in copy.read_bytes()
    assert board.read_bytes() == original
    assert b'"copy.kicad_pro"' in copy.with_suffix(".kicad_pro").read_bytes()
    assert {p.name for p in copy.parent.iterdir() if not p.name.startswith(".okm")} == {
        "copy.kicad_pcb",
        "copy.kicad_pro",
        "copy.kicad_dru",
    }
    status = await tools.ok("get_kicad_status", board=str(board))
    assert status["board_check"]["open_in_kicad"] is True

    # 013: the wrong board is never saved.
    other = write_demo(tmp_path / "other", name="other")
    before = without_state(other.folder)
    error = await tools.fail("save_board", board=str(other.board))
    assert error["kind"] == "wrong_document"
    assert board.name in str(error["open_documents"])
    assert without_state(other.folder) == before
    assert board.read_bytes() == original

    # SC-INV-PRJ-013: settings of an open project are refused.
    project = board.with_suffix(".kicad_pro")
    settings = project.read_bytes()
    for name, change in (
        (
            "set_kicad_project_settings",
            {"project": str(project), "section": "text_variables", "values": {"A": "1"}},
        ),
        (
            "import_project_settings",
            {
                "source": str(other.project),
                "target": str(project),
                "categories": ["net_classes"],
            },
        ),
    ):
        error = await tools.fail(name, **change)
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    error = await tools.fail("rename_project", project=str(project), new_name="x")
    assert error["reason"] == "file_open_in_kicad"
    assert project.read_bytes() == settings

    # 012: the right board.
    saved = await tools.ok("save_board", **args, allow_format_upgrade=True)
    assert saved["saved"]
    assert saved["changed"]
    assert saved["format_upgraded"] is ten
    assert b"LIVE ONLY" in board.read_bytes()
    opened = await tools.ok("open_project", project=str(project))
    assert opened["files"]["board"]["revision"] == saved["revision"]
    again = await tools.ok("save_board", **args)
    assert again["saved"]
    assert not again["format_upgraded"]
