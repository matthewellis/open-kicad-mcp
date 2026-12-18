# SPDX-License-Identifier: Apache-2.0
"""Imports of other tools' designs. The tools belong to the project domain's ``import`` toolset."""

from __future__ import annotations

from open_kicad_mcp.toolsets import ToolSpec

from .boards import ImportBoardInput, ImportBoardOutput, import_board
from .eagle import ImportEagleInput, ImportEagleOutput, import_eagle_project

IMPORT_TOOLS = (
    ToolSpec(
        name="import_eagle_project",
        description="Convert an Autodesk Eagle design (XML .brd, and .sch when present) into a "
        "new KiCad project folder: the board through kicad-cli, the schematic with a built-in "
        "converter.",
        input=ImportEagleInput,
        output=ImportEagleOutput,
        handler=import_eagle_project,
        mode_class="write",
        access="write-file",
        idempotent=False,
    ),
    ToolSpec(
        name="import_board",
        description="Convert a third-party PCB layout (Altium, CADSTAR, Eagle, Fabmaster, PADS, "
        "P-CAD, SolidWorks PCB) to a .kicad_pcb with kicad-cli. Layout only; needs KiCad 10.",
        input=ImportBoardInput,
        output=ImportBoardOutput,
        handler=import_board,
        mode_class="write",
        access="write-file",
        idempotent=False,
    ),
)
