# SPDX-License-Identifier: Apache-2.0
"""Toolset ``sch_hierarchy``: sheets, pages and variants. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from ..common import SheetInput
from . import files, pins, sheets, top_level, tree, variant_edit, variants

TOOLSET = Toolset(
    name="sch_hierarchy",
    domain="schematic",
    description="Create schematic files, set up pages, build hierarchies from sheet boxes and "
    "their pins, and define KiCad 10 assembly variants.",
    tools=(
        ToolSpec(
            name="create_schematic",
            description="Create a new, empty .kicad_sch file, in the format of the project it lies "
            "in. Never overwrites a file and creates no project.",
            input=files.CreateSchematicInput,
            output=files.CreateSchematicOutput,
            handler=files.create_schematic,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="set_schematic_page",
            description="Set a sheet's paper size, its title block, or the drawing sheet of the "
            "project.",
            input=files.SetPageInput,
            output=files.SetPageOutput,
            handler=files.set_schematic_page,
            mode_class="write",
            access="write-file",
            aliases=("set_schematic_paper",),
        ),
        ToolSpec(
            name="add_hierarchical_sheet",
            description="Add a sheet box that shows a child schematic, which is created if missing."
            " The parts of an existing child get designators for the new use.",
            input=sheets.AddSheetInput,
            output=sheets.AddSheetOutput,
            handler=sheets.add_hierarchical_sheet,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=("create_hierarchical_subsheet",),
        ),
        ToolSpec(
            name="edit_hierarchical_sheet",
            description="Rename, move, resize or repoint a sheet box, or set its properties, flags "
            "and page number.",
            input=sheets.EditSheetInput,
            output=sheets.EditSheetOutput,
            handler=sheets.edit_hierarchical_sheet,
            mode_class="write",
            access="write-file",
            aliases=("edit_sheet", "set_sheet_property"),
        ),
        ToolSpec(
            name="move_hierarchical_sheet",
            description="Move a sheet box and its pins. Wires on the parent sheet stay where they "
            "are.",
            input=sheets.MoveSheetInput,
            output=sheets.MoveSheetOutput,
            handler=sheets.move_hierarchical_sheet,
            mode_class="write",
            access="write-file",
            aliases=("move_sheet",),
        ),
        ToolSpec(
            name="delete_hierarchical_sheet",
            description="Remove a sheet box from its parent. The child file is kept, and so are its"
            " other uses.",
            input=sheets.DeleteSheetInput,
            output=sheets.DeleteSheetOutput,
            handler=sheets.delete_hierarchical_sheet,
            mode_class="write",
            access="write-file",
            destructive=True,
            idempotent=False,
            aliases=("delete_sheet", "remove_hierarchical_sheet"),
        ),
        ToolSpec(
            name="duplicate_hierarchical_sheet",
            description="Copy a child schematic to a new file and add a box for it, with new "
            "designators. Sheets inside the copy are shared, not copied.",
            input=sheets.DuplicateSheetInput,
            output=sheets.DuplicateSheetOutput,
            handler=sheets.duplicate_hierarchical_sheet,
            mode_class="write",
            access="write-file",
            idempotent=False,
            aliases=("duplicate_sheet",),
        ),
        ToolSpec(
            name="get_sheet_hierarchy",
            description="Get the tree of sheets below a schematic, with their boxes, pages, pins "
            "and properties.",
            input=tree.HierarchyInput,
            output=tree.HierarchyOutput,
            handler=tree.get_sheet_hierarchy,
            aliases=("get_sheet_properties",),
        ),
        ToolSpec(
            name="renumber_sheet_pages",
            description="Number all sheets of a design 1, 2, 3 ... in depth-first order.",
            input=tree.RenumberInput,
            output=tree.RenumberOutput,
            handler=tree.renumber_sheet_pages,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="import_sheet_pins",
            description="Add a pin to a sheet box for every hierarchical label of the child that "
            "has none.",
            input=pins.ImportPinsInput,
            output=pins.ImportPinsOutput,
            handler=pins.import_sheet_pins,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="add_sheet_pin",
            description="Add one pin to the edge of a sheet box.",
            input=pins.AddPinInput,
            output=pins.AddPinOutput,
            handler=pins.add_sheet_pin,
            mode_class="write",
            access="write-file",
            idempotent=False,
        ),
        ToolSpec(
            name="edit_sheet_pin",
            description="Rename a sheet pin, change its type, or move it along its edge or to "
            "another one.",
            input=pins.EditPinInput,
            output=pins.EditPinOutput,
            handler=pins.edit_sheet_pin,
            mode_class="write",
            access="write-file",
        ),
        ToolSpec(
            name="delete_sheet_pin",
            description="Remove one pin from a sheet box. The label inside the child stays.",
            input=pins.DeletePinInput,
            output=pins.DeletePinOutput,
            handler=pins.delete_sheet_pin,
            mode_class="write",
            access="write-file",
            destructive=True,
            idempotent=False,
        ),
        ToolSpec(
            name="validate_sheet_pins",
            description="Compare the pins of every sheet box with the hierarchical labels of its "
            "child, and find pins that are off their edge.",
            input=SheetInput,
            output=pins.ValidatePinsOutput,
            handler=pins.validate_sheet_pins,
        ),
        ToolSpec(
            name="set_top_level_sheets",
            description="List, add, remove, rename or reorder the top-level sheets of a KiCad 10 "
            "project. 'add' creates a missing sheet file.",
            input=top_level.TopLevelInput,
            output=top_level.TopLevelOutput,
            handler=top_level.set_top_level_sheets,
            mode_class="write",
            access="write-project-file",
        ),
        ToolSpec(
            name="list_variants",
            description="List the assembly variants of a project, and for one of them the resolved "
            "values and flags of every part.",
            input=variants.ListVariantsInput,
            output=variants.ListVariantsOutput,
            handler=variants.list_variants,
        ),
        ToolSpec(
            name="create_variant",
            description="Add an assembly variant to a project. Needs KiCad 10.",
            input=variants.CreateVariantInput,
            output=variants.CreateVariantOutput,
            handler=variants.create_variant,
            mode_class="write",
            access="write-project-file",
            idempotent=False,
        ),
        ToolSpec(
            name="edit_variant",
            description="Rename, copy, delete or describe an assembly variant in the project and "
            "in every clause that names it, or switch the variant shown in KiCad's PCB editor. "
            "Needs KiCad 10.",
            input=variant_edit.EditVariantInput,
            output=variant_edit.EditVariantOutput,
            handler=variant_edit.edit_variant,
            mode_class="write",
            access="write-project-file",
            destructive=True,
        ),
        ToolSpec(
            name="get_component_variant",
            description="Get what one variant changes about a part, for each unit and use. Needs "
            "KiCad 10.",
            input=variants.ComponentVariantInput,
            output=variants.ComponentVariantOutput,
            handler=variants.get_component_variant,
        ),
        ToolSpec(
            name="set_component_variant",
            description="Set or clear what a variant changes about a part or a whole sheet: whether"
            " it is fitted, its other flags, and its fields. Needs KiCad 10.",
            input=variants.SetVariantInput,
            output=variants.SetVariantOutput,
            handler=variants.set_component_variant,
            mode_class="write",
            access="write-file",
        ),
    ),
)
