# SPDX-License-Identifier: Apache-2.0
"""set_top_level_sheets and edit_variant against kicad-cli 9 and 10, and a live board."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board.access import open_live_board
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import KiCadSandbox
from tests.helpers import Tools
from tests.kicad.board_fakes import context, live_board

from .builder import Design, write_library
from .conftest import KiCadTools
from .test_hierarchy_kicad import bom, netlist, rules
from .test_hierarchy_m11 import lite_design

__all__ = ["live_board"]
pytestmark = pytest.mark.kicad


async def test_top_level_sheets_load(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-INV-SCH-019 and 020: KiCad reads the new sheet and the project after the change."""
    design = Design(tmp_path / "p", major=kicad_tools.major)
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    root = design.write()
    args = {"project": str(root.parent), "action": "add", "file": "power", "name": "Power"}
    if kicad_tools.major < 10:
        error = await kicad_tools.fail("set_top_level_sheets", **args)
        assert error["capability"] == "fmt_multi_top_sheets"
        return
    await kicad_tools.ok("set_top_level_sheets", **args)
    await rules(kicad_tools, root.parent / "power.kicad_sch")
    # kicad-cli 10.0.6 reads only the project's own root, so the netlist has R1 alone.
    assert [part.reference for part in (await netlist(kicad_tools, root)).components] == ["R1"]


async def test_scn_inv_sch_021_bom_follows_the_rename(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    if kicad_tools.major < 10:
        pytest.skip("variants need KiCad 10; SC-INV-SCH-022 checks the refusal without KiCad")
    root = await lite_design(kicad_tools, tmp_path)
    write_library(root.parent, ["R"])
    args = {"project": str(root.parent), "action": "rename", "variant": "LITE", "new_name": "BASIC"}
    plan = await kicad_tools.ok("edit_variant", **args)
    revision = plan["plan_revision"]
    await kicad_tools.ok("edit_variant", **args, dry_run=False, expected_plan_revision=revision)
    shown = await bom(kicad_tools, root, "--variant", "BASIC", "--exclude-dnp")
    assert sorted(shown) == ["R1"]
    assert sorted(await bom(kicad_tools, root, "--exclude-dnp")) == ["R1", "R2"]


async def test_scn_inv_sch_022_live_current_variant(
    kicad_sandbox: KiCadSandbox, live_board: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    for name, value in kicad_sandbox.client_env.items():
        monkeypatch.setenv(name, value)
    tools = Tools(tmp_path, allowed_roots=(tmp_path, live_board.parent))
    before = live_board.read_bytes()
    args = {
        "project": str(tmp_path),
        "action": "set_current",
        "variant": "LITE",
        "target": "live_board",
        "board": str(live_board),
    }
    error = await tools.fail("edit_variant", **args)
    if error["kind"] == "unsupported_capability":
        # KiCad 9.0.6 and 10.0.6 do not handle the variant commands of the IPC API.
        assert error["capability"] == "ipc_current_variant"
        assert live_board.read_bytes() == before
        return
    assert error["kind"] == "not_found"
    live = await open_live_board(context(live_board.parent), str(live_board))
    await live.command(lambda b: b.add_variant("LITE"), operation="test", capability="test")
    try:
        body = await tools.ok("edit_variant", **args)
        assert body["current_variant"] == "LITE"
        assert body["changed"]
        assert body["variants"] == [{"name": "LITE", "description": "", "current": True}]
        body = await tools.ok("edit_variant", **{**args, "variant": "< Default >"})
        assert body["current_variant"] == "< Default >"
        assert body["changed"]
    finally:
        await live.command(lambda b: b.set_current_variant(None), operation="test", capability="t")
        await live.command(lambda b: b.delete_variant("LITE"), operation="test", capability="test")
    assert live_board.read_bytes() == before
