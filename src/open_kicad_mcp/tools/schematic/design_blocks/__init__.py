# SPDX-License-Identifier: Apache-2.0
"""Toolset ``design_blocks``: reusable circuit blocks. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import listing, placing, saving, updating

TOOLSET = Toolset(
    name="design_blocks",
    domain="schematic",
    description="List, save, place and update design blocks: reusable schematic fragments, "
    "with their board layout on KiCad 10, kept in design-block libraries.",
    tools=(
        ToolSpec(
            name="list_design_blocks",
            description="List and search the design blocks of the global and project tables, "
            "with their description, keywords, default fields and what each contains.",
            input=listing.ListBlocksInput,
            output=listing.ListBlocksOutput,
            handler=listing.list_design_blocks,
        ),
        ToolSpec(
            name="save_design_block",
            description="Save a sheet or a selection, and on KiCad 10 the matching board "
            "layout, as a new block in a design-block library.",
            input=saving.SaveBlockInput,
            output=saving.SaveBlockOutput,
            handler=saving.save_design_block,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="place_design_block",
            description="Place a design block on a sheet, inline or as a new hierarchical sheet, "
            "optionally repeated, linked to the library (KiCad 10) and laid out on the board. "
            "Dry run by default.",
            input=placing.PlaceBlockInput,
            output=placing.PlaceBlockOutput,
            handler=placing.place_design_block,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="update_design_block",
            description="Save a linked placement back to its library block, or update every "
            "linked placement from the library, keeping designators (KiCad 10). Dry run by "
            "default.",
            input=updating.UpdateBlockInput,
            output=updating.UpdateBlockOutput,
            handler=updating.update_design_block,
            mode_class="write",
            access="write-file",
            destructive=True,
        ),
    ),
)
