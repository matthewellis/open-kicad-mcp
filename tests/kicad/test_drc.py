# SPDX-License-Identifier: Apache-2.0
"""The guard that every DRC run passes. Nothing here may start KiCad: a miss would hang it."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.documents import blank_project
from open_kicad_mcp.kicad.sexpr import build, parse_file
from tests.fixtures.generator import write_divider_project

CREEPAGE = '(version 1)\n(rule "x" (constraint creepage (min 5mm)))\n'
EMPTY: dict[str, Any] = {
    "kicad_version": "10.0.6",
    "coordinate_units": "mm",
    "violations": [],
    "unconnected_items": [],
    "schematic_parity": [],
}


class FakeRunner:
    """Records what would have been run, and answers with a report."""

    path = "kicad-cli"

    def __init__(self, report: dict[str, Any] | None = None) -> None:
        self.calls: list[Sequence[Any]] = []
        self.boards: list[str] = []
        self.report = json.dumps(report or EMPTY).encode()

    async def run(self, args: Sequence[Any], **_: Any) -> cli.CliResult:
        self.calls.append(args)
        self.boards.append(Path(args[-1]).read_text())
        return cli.CliResult(0, "", "", contents={"drc.json": self.report})


async def drc(runner: FakeRunner, board: Path, **options: Any) -> None:
    await cli.run_drc(cast(cli.CliRunner, runner), board, **options)


def write(folder: Path, rules: str, *, outline: bool) -> Path:
    project = write_divider_project(folder)
    project.board.with_suffix(".kicad_dru").write_text(rules)
    if not outline:
        document = parse_file(project.board)
        for node in list(document.root.find_all("gr_rect")):
            document.root.remove(node)
        project.board.write_bytes(document.to_bytes())
    return project.board


@pytest.mark.parametrize(
    "rules",
    [
        CREEPAGE,
        CREEPAGE.replace("creepage", '"creepage"'),
        CREEPAGE.upper(),
        CREEPAGE + "(rule broken",
        "(version 1)\n(rule x (constraint ${kind} (min 5mm)))",
    ],
)
async def test_creepage_without_outline_is_refused(tmp_path: Path, rules: str) -> None:
    board, runner = write(tmp_path / "p", rules, outline=False), FakeRunner()
    with pytest.raises(OkmError) as caught:
        await drc(runner, board)
    assert caught.value.reason == "creepage_needs_outline"
    assert "outline" in (caught.value.hint or "")
    assert runner.calls == []


async def test_an_open_outline_is_not_enough(tmp_path: Path) -> None:
    board, runner = write(tmp_path / "p", CREEPAGE, outline=False), FakeRunner()
    document = parse_file(board)
    line = build("gr_line", build("start", 105, 95), build("end", 127, 95), build("width", 0.05))
    line.append(build("layer", "Edge.Cuts"))
    document.root.append(line)
    board.write_bytes(document.to_bytes())
    with pytest.raises(OkmError):
        await drc(runner, board)
    assert runner.calls == []


async def test_rules_behind_a_link_or_a_variable_count(tmp_path: Path) -> None:
    board, runner = write(tmp_path / "p", CREEPAGE, outline=False), FakeRunner()
    link = tmp_path / "other.kicad_pcb"
    link.symlink_to(board)
    with pytest.raises(OkmError):
        await drc(runner, link)
    rules = board.with_suffix(".kicad_dru")
    rules.write_text("(version 1)\n(rule x (constraint clearance (min ${gap})))\n")
    project = json.loads(blank_project("p"))
    project["text_variables"] = {"gap": "5mm))(constraint creepage (min 5mm"}
    board.with_suffix(".kicad_pro").write_text(json.dumps(project))
    with pytest.raises(OkmError):
        await drc(runner, board)
    assert runner.calls == []


async def test_harmless_boards_are_checked(tmp_path: Path) -> None:
    board, runner = write(tmp_path / "a", "# creepage\n(version 1)\n", outline=False), FakeRunner()
    await drc(runner, board)
    assert len(runner.calls) == 1
    # With a rule and an outline KiCad first judges the outline alone, without the rule.
    board, runner = write(tmp_path / "b", CREEPAGE, outline=True), FakeRunner()
    await drc(runner, board)
    assert len(runner.calls) == 2
    assert runner.calls[1][-1] == board
    assert "Edge.Cuts" in runner.boards[0]
    assert "segment" not in runner.boards[0]


async def test_an_outline_that_kicad_rejects_is_refused(tmp_path: Path) -> None:
    board = write(tmp_path / "p", CREEPAGE, outline=True)
    bad = {"type": "invalid_outline", "severity": "error", "description": "", "items": []}
    runner = FakeRunner({**EMPTY, "violations": [bad]})
    with pytest.raises(OkmError):
        await drc(runner, board)
    assert len(runner.calls) == 1
