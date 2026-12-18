# SPDX-License-Identifier: Apache-2.0
"""What the checking tools share: positions, severities, reports and file arguments."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.board import board_path
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

RANKS = {"info": 0, "warning": 1, "error": 2}
Severity = Literal["error", "warning", "info"]
CheckTimeout = Annotated[int, Field(ge=10, le=1800, description="Limit for kicad-cli.")]


class Point(Record):
    x: float
    y: float


def point(pos: cli.Position | None) -> Point | None:
    return None if pos is None else Point(x=pos.x, y=pos.y)


def report_path(raw: str, ctx: ToolContext) -> Path:
    """Where a JSON report may go: a new file, or an earlier report."""
    path = output_path(raw, ctx.settings)
    if path.exists() and path.suffix.lower() != ".json":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The output exists and is not a .json file, so it is not overwritten.",
            field="output",
            reason="output_is_not_json",
        )
    return path


class ProjectOrBoard(ToolInput):
    project: str | None = Field(None, description="Project file or directory. Or use board.")
    board: str | None = Field(None, description="The project's .kicad_pcb.")


def project_of(args: ProjectOrBoard, ctx: ToolContext) -> ProjectFiles:
    """The project of a ``project`` or ``board`` argument. Its file must exist."""
    if (args.project is None) == (args.board is None):
        raise OkmError(ErrorKind.INVALID_ARGUMENT, "Give either project or board.", reason="one_of")
    if args.project is not None:
        return resolve_project(args.project, ctx.settings)
    board = board_path(ctx, args.board or "")
    # KiCad reads the settings of exactly this file, so no other project will do.
    file = board.with_suffix(".kicad_pro")
    if not file.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no project file {file.name} beside the board.",
            what="project_file",
            name=file.name,
            path=str(file),
        )
    return ProjectFiles(file)


def need_kind(given: bool, message: str) -> None:
    if not given:
        raise OkmError(ErrorKind.INVALID_ARGUMENT, message, reason="nothing_to_change")
