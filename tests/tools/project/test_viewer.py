# SPDX-License-Identifier: Apache-2.0
"""open_schematic_viewer. No test opens a window: the configured viewer is a stub script."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.tools.project import viewer
from tests.helpers import Tools
from tests.tools.project.conftest import KiCadTools
from tests.tools.project.demo import tree, write_demo


def stub(tmp_path: Path, code: int = 0) -> tuple[Path, Path]:
    record = tmp_path / "viewer-args"
    script = tmp_path / "viewer.sh"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\nexit {code}\n')
    script.chmod(0o755)
    return script, record


def wait_for(path: Path, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


async def test_scn_prj_047_schematic_viewer_in_sandbox(tmp_path: Path) -> None:
    project = write_demo(tmp_path / "demo")
    before = tree(project.folder)
    script, record = stub(tmp_path)
    tools = Tools(tmp_path, schematic_viewer=f"{script} --flag")
    result = await tools.ok("open_schematic_viewer", schematic=str(project.schematic))
    assert result["viewer"] == "configured"
    assert result["pid"]
    assert result["pages"] == []
    wait_for(record)
    assert record.read_text().splitlines() == ["--flag", str(project.schematic)]

    refused = await Tools(tmp_path).fail(
        "open_schematic_viewer", schematic=str(project.schematic), viewer="system"
    )
    assert refused["kind"] == "not_permitted"
    assert refused["reason"] == "test_sandbox"
    auto = await Tools(tmp_path).fail("open_schematic_viewer", schematic=str(project.schematic))
    assert auto["reason"] == "test_sandbox"
    assert tree(project.folder) == before


async def test_viewer_errors(tmp_path: Path) -> None:
    project = write_demo(tmp_path / "demo")
    schematic = str(project.schematic)
    failing, _ = stub(tmp_path, code=3)
    failed = await Tools(tmp_path, schematic_viewer=str(failing)).fail(
        "open_schematic_viewer", schematic=schematic
    )
    assert failed["kind"] == "external_tool_failed"
    assert failed["exit_code"] == 3
    relative = await Tools(tmp_path, schematic_viewer="viewer.sh").fail(
        "open_schematic_viewer", schematic=schematic
    )
    assert relative["kind"] == "invalid_configuration"
    none = await Tools(tmp_path).fail(
        "open_schematic_viewer", schematic=schematic, viewer="configured"
    )
    assert none["reason"] == "viewer_not_configured"
    missing = await Tools(tmp_path).fail(
        "open_schematic_viewer", schematic=str(tmp_path / "none.kicad_sch")
    )
    assert missing["kind"] == "not_found"


@pytest.mark.kicad
async def test_pages_render_and_follow_changes(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """The system mode's rendering and watching, without opening anything."""
    project = write_demo(tmp_path / "demo", major=kicad_tools.major)
    before = tree(project.folder)
    render_dir = tmp_path / "pages"
    render_dir.mkdir()
    runner = CliRunner(kicad_tools.server.settings.kicad_cli or "", timeout_s=120)
    pages, sheets = await viewer.render(runner, project.schematic, render_dir)
    assert [p.sheet_path for p in pages] == ["/", "/Child/"]
    assert all(Path(p.svg_path).is_file() for p in pages)
    assert {s.name for s in sheets} == {"demo.kicad_sch", "child.kicad_sch"}
    assert tree(project.folder) == before  # rendering works from a copy

    child = Path(pages[1].svg_path)
    child.unlink()
    watcher = viewer.Watcher(project.schematic, render_dir, runner.path, sheets)
    viewer._watch(watcher)  # pyright: ignore[reportPrivateUsage]
    try:
        time.sleep(1.5)
        text = (project.folder / "child.kicad_sch").read_text()
        (project.folder / "child.kicad_sch").write_text(text.replace('"R11"', '"R11"', 1) + "\n")
        wait_for(child, 120)
        assert child.is_file()
    finally:
        viewer.stop_watching()
