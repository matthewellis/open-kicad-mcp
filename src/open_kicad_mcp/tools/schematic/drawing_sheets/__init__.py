# SPDX-License-Identifier: Apache-2.0
"""Toolset ``drawing_sheets``: page frames. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import sheets

TOOLSET = Toolset(
    name="drawing_sheets",
    domain="schematic",
    description="Read, preview, create and edit drawing sheets (.kicad_wks): the page frame "
    "and title block drawn around schematics and boards.",
    tools=(
        ToolSpec(
            name="get_drawing_sheet",
            description="Read a drawing sheet, or the one a project uses: its setup and every "
            "item with its repeats, page option and keywords, optionally with a preview.",
            input=sheets.GetDrawingSheetInput,
            output=sheets.GetDrawingSheetOutput,
            handler=sheets.get_drawing_sheet,
        ),
        ToolSpec(
            name="set_drawing_sheet",
            description="Create a drawing sheet, add, edit or delete its lines, rectangles, "
            "texts, polygons and images, change its setup, or append another sheet's items.",
            input=sheets.SetDrawingSheetInput,
            output=sheets.SetDrawingSheetOutput,
            handler=sheets.set_drawing_sheet,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
    ),
)
