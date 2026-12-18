# SPDX-License-Identifier: Apache-2.0
"""Toolset ``sch_layout``: how a sheet looks. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import check, fields, render, tidy

TOOLSET = Toolset(
    name="sch_layout",
    domain="schematic",
    description="Draw schematic sheets as pictures, read where things are, find overlaps and text "
    "that is hard to read, and tidy fields and labels without changing any connection.",
    tools=(
        ToolSpec(
            name="check_schematic_overlaps",
            description="Find symbols whose bodies collide, labels stacked on one another and "
            "wires that run on top of each other.",
            input=check.OverlapsInput,
            output=check.OverlapsOutput,
            handler=check.check_schematic_overlaps,
            aliases=("find_overlapping_elements",),
        ),
        ToolSpec(
            name="find_wires_crossing_symbols",
            description="Find wires drawn across a symbol, and pins that a wire passes without "
            "being connected to it.",
            input=check.CrossingInput,
            output=check.CrossingOutput,
            handler=check.find_wires_crossing_symbols,
        ),
        ToolSpec(
            name="check_schematic_legibility",
            description="Report what makes one sheet hard to read: text on other text, on bodies "
            "or on wires, overlapping bodies, and things on the title block or outside the frame.",
            input=check.LegibilityInput,
            output=check.LegibilityOutput,
            handler=check.check_schematic_legibility,
        ),
        ToolSpec(
            name="get_schematic_layout",
            description="Get the position and bounds of everything on a sheet or in a rectangle "
            "of it. Use it to plan where to place things.",
            input=check.LayoutInput,
            output=check.LayoutOutput,
            handler=check.get_schematic_layout,
            aliases=("get_elements_in_region",),
        ),
        ToolSpec(
            name="lint_schematic_offgrid",
            description="List wire ends, symbols, labels and other points that are off the grid. "
            "With fix, move those that are only slightly off.",
            input=tidy.OffGridInput,
            output=tidy.OffGridOutput,
            handler=tidy.lint_schematic_offgrid,
            mode_class="write",
            access="write-file",
            aliases=("lint_offgrid", "snap_to_grid"),
        ),
        ToolSpec(
            name="lint_schematic_cosmetic",
            description="Hide pin names that say nothing, and turn labels on pins so that their "
            "text runs away from the part. Changes the sheet's copy of the symbols, not the "
            "library.",
            input=tidy.CosmeticInput,
            output=tidy.CosmeticOutput,
            handler=tidy.lint_schematic_cosmetic,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="suggest_schematic_declutter",
            description="Propose new directions for labels whose text runs into other labels or "
            "symbols. Their anchors stay. Plans by default; apply with dry_run false and the "
            "plan_revision.",
            input=tidy.DeclutterInput,
            output=tidy.DeclutterOutput,
            handler=tidy.suggest_schematic_declutter,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="autoplace_schematic_fields",
            description="Move the fields of symbols to free places beside the body, or back to "
            "where the symbol defines them.",
            input=fields.AutoplaceInput,
            output=fields.AutoplaceOutput,
            handler=fields.autoplace_schematic_fields,
            mode_class="write",
            access="write-file",
            aliases=("reset_schematic_field_positions",),
        ),
        ToolSpec(
            name="set_schematic_field_position",
            description="Place fields of symbols at positions on the sheet, with the angle and "
            "justification as they are to be seen.",
            input=fields.FieldPositionInput,
            output=fields.FieldPositionOutput,
            handler=fields.set_schematic_field_position,
            mode_class="write",
            access="write-file",
            aliases=(
                "set_schematic_property_position",
                "batch_set_schematic_property_positions",
            ),
        ),
        ToolSpec(
            name="render_schematic",
            description="Get a picture of one sheet or a part of it, as PNG or SVG. It can "
            "highlight nets.",
            input=render.RenderInput,
            output=render.RenderOutput,
            handler=render.render_schematic,
            aliases=(
                "get_schematic_view",
                "render_schematic_png",
                "get_schematic_view_region",
            ),
        ),
        ToolSpec(
            name="set_visual_baseline",
            description="Save a picture of a sheet in the project's .okm folder, to compare "
            "later versions with. Replaces an earlier one of the same name.",
            input=render.SetBaselineInput,
            output=render.SetBaselineOutput,
            handler=render.set_visual_baseline,
            mode_class="write",
            access="write-project-file",
            destructive=True,
        ),
        ToolSpec(
            name="compare_visual_baseline",
            description="Draw a sheet again and report how much differs from its saved picture.",
            input=render.CompareBaselineInput,
            output=render.CompareBaselineOutput,
            handler=render.compare_visual_baseline,
        ),
    ),
)
