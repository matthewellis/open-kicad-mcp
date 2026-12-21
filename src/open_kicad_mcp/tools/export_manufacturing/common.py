# SPDX-License-Identifier: Apache-2.0
"""Result fields and schematic input shared by the export tools (spec E6)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field

from open_kicad_mcp.kicad.export import Exported, input_path
from open_kicad_mcp.kicad.schematic import Hierarchy, find_hierarchy, walk_hierarchy
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolOutput


class SourceFile(Record):
    path: str
    revision: str


class WrittenFile(Record):
    path: str
    bytes: int


class CliRun(Record):
    path: str
    version: str
    argv: list[str]
    exit_code: int
    duration_ms: int


CheckedSource = Literal["saved_file", "live_copy"]
CHECKED_SOURCE = (
    "For a board: live_copy when a copy of the board open in KiCad was read, unsaved changes "
    "included; saved_file otherwise. Null for other inputs."
)


class ExportResult(ToolOutput):
    output: str
    files: list[WrittenFile] = Field(description="The files that this call wrote.")
    source: SourceFile
    checked_source: CheckedSource | None = Field(default=None, description=CHECKED_SOURCE)


class ExportOutput(ExportResult):
    kicad_cli: CliRun


class ExportRunsOutput(ExportResult):
    """For tools that may run kicad-cli more than once."""

    kicad_cli: CliRun | list[CliRun]


def export_facts(done: Exported, output: Path, ctx: ToolContext) -> dict[str, object]:
    """The fields of ``ExportOutput`` or ``ExportRunsOutput``. Passes the run's warnings on."""
    for warning in done.warnings:
        ctx.warn(warning["code"], warning["message"])
    runs = [CliRun(**run) for run in done.runs]
    return {
        "output": str(output),
        "files": [WrittenFile(**f) for f in done.listing],
        "source": SourceFile(**done.source),
        "checked_source": done.checked_source,
        "kicad_cli": runs if len(runs) > 1 else runs[0],
    }


def read_design(raw: str, ctx: ToolContext) -> Hierarchy:
    """The design below a root schematic. Warns when kicad-cli will export only a part of it."""
    path = input_path(raw, "schematic", ".kicad_sch", ctx.settings)
    roots = ctx.settings.allowed_roots
    design = find_hierarchy(path, allowed_roots=roots)
    if design.root.path != path:
        ctx.warn(
            "not_root_sheet",
            f"{path.name} is a sub-sheet of {design.root.path}. Only this sheet and those below "
            "it are exported, and references may be wrong.",
        )
        design = walk_hierarchy(path, allowed_roots=roots)
    for problem in design.problems:
        ctx.warn("incomplete_design", problem.message)
    return design
