# SPDX-License-Identifier: Apache-2.0
"""Project scenarios against real, private KiCad programs."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall
from tests.fixtures.generator import write_empty_project
from tests.helpers import Tools

from .test_project import write_template

pytestmark = pytest.mark.kicad


async def test_scn_sc_prj_001_and_004_load_in_kicad(
    kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    tools = Tools(tmp_path, kicad_cli=str(kicad_install.cli))
    template = write_template(tmp_path / "template", 9)
    plain = await tools.ok("create_project", directory=str(tmp_path / "p"), name="p")
    copied = await tools.ok(
        "create_project", directory=str(tmp_path / "t"), name="t", template_board=str(template)
    )
    old = kicad_install.version.startswith("9.")
    assert ("created_in_kicad10_format" in str(plain.get("warnings"))) is old
    if old:
        pytest.skip("KiCad 9 cannot open KiCad 10 files")

    env = private_env(tmp_path / "env")

    def cli(*args: str) -> None:
        command = [str(kicad_install.cli), *args]
        done = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=90, check=False
        )
        assert done.returncode == 0, done.stdout + done.stderr

    for made in (plain["project"], copied["project"]):
        sheet_pdf, board_pdf = str(tmp_path / "s.pdf"), str(tmp_path / "b.pdf")
        cli("sch", "export", "pdf", "-o", sheet_pdf, made["schematic"])
        cli("pcb", "export", "pdf", "-l", "F.Cu", "-o", board_pdf, made["board"])
        cli("pcb", "drc", "-o", str(tmp_path / "drc.rpt"), made["board"])


async def test_scn_sc_prj_008_and_029(kicad_sandbox: KiCadSandbox, tmp_path: Path) -> None:
    board = kicad_sandbox.board
    tools = Tools(tmp_path, allowed_roots=(tmp_path, board.parent))
    other = write_empty_project(tmp_path / "other", name="other")

    status = await tools.ok("get_kicad_status", board=str(board))
    assert status["running"]
    assert status["ipc"]["responsive"]
    assert status["ipc"]["kicad_version"]
    assert str(board.resolve()) in [
        str(Path(d["path"]).resolve()) for d in status["open_documents"] if d["path"]
    ]
    assert status["board_check"]["open_in_kicad"] is True
    assert status["board_check"]["write_route"] == "live"
    status = await tools.ok("get_kicad_status", board=str(other.board))
    assert status["board_check"]["open_in_kicad"] is False
    assert status["board_check"]["write_route"] == "file"

    described = await tools.ok("open_project", project=str(other.project))
    assert described["live"]["kicad_reachable"]
    assert described["live"]["board_open"] is False
    if not board.with_suffix(".kicad_pro").exists():
        board.with_suffix(".kicad_pro").write_text("{}")
    described = await tools.ok("open_project", project=str(board))
    assert described["live"]["board_open"] is True
