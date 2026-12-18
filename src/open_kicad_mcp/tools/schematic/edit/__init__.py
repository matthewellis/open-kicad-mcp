# SPDX-License-Identifier: Apache-2.0
"""Toolset ``sch_edit``: symbols, texts and rectangles of one schematic sheet."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from open_kicad_mcp.toolsets import ToolInput, ToolOutput, Toolset, ToolSpec

from ..common import SheetInput
from .annotate import AnnotateInput, AnnotateOutput, annotate_schematic
from .arrange import AlignInput, AlignOutput, align_schematic_items
from .copying import CopyInput, CopyOutput, copy_schematic_items
from .delete import (
    DeleteComponentInput,
    DeleteComponentOutput,
    DeleteItemsInput,
    DeleteItemsOutput,
    delete_schematic_component,
    delete_schematic_items,
)
from .drawing import (
    AddTextInput,
    AddTextOutput,
    ListRectanglesOutput,
    ListTextsInput,
    ListTextsOutput,
    SetRectangleInput,
    SetRectangleOutput,
    add_schematic_text,
    list_schematic_rectangles,
    list_schematic_texts,
    set_schematic_rectangle,
)
from .fields import (
    BatchEditInput,
    BatchEditOutput,
    EditComponentInput,
    EditComponentOutput,
    RemovePropertyInput,
    RemovePropertyOutput,
    SetPropertyInput,
    SetPropertyOutput,
    batch_edit_schematic_components,
    edit_schematic_component,
    remove_schematic_component_property,
    set_schematic_component_property,
)
from .footprints import AssignInput, AssignOutput, assign_footprints
from .groups import SetGroupInput, SetGroupOutput, set_schematic_group
from .images import SetImageInput, SetImageOutput, set_schematic_image
from .inspect import (
    GetComponentInput,
    GetComponentOutput,
    ListComponentsInput,
    ListComponentsOutput,
    PinLocationsInput,
    PinLocationsOutput,
    get_schematic_component,
    get_schematic_pin_locations,
    list_schematic_components,
)
from .library import (
    RemapInput,
    RemapOutput,
    ReplaceSymbolInput,
    ReplaceSymbolOutput,
    SetEmbeddedPropertyInput,
    SetEmbeddedPropertyOutput,
    UpdateSymbolsInput,
    UpdateSymbolsOutput,
    remap_symbol_lib_ids,
    replace_schematic_symbol,
    set_embedded_symbol_property,
    update_symbols_from_library,
)
from .move import (
    BatchMoveInput,
    GroupOutput,
    MoveComponentInput,
    MoveComponentOutput,
    MoveRegionInput,
    MoveRegionOutput,
    RotateComponentInput,
    RotateComponentOutput,
    batch_move_schematic_components,
    move_schematic_component,
    move_schematic_region,
    rotate_schematic_component,
)
from .place import (
    AddComponentInput,
    AddComponentOutput,
    BatchAddInput,
    BatchAddOutput,
    add_schematic_component,
    batch_add_schematic_components,
)
from .repeat import RepeatInput, RepeatOutput, repeat_schematic_item
from .restyle import RestyleInput, RestyleOutput, restyle_schematic_items
from .search import (
    ReplaceInput,
    ReplaceOutput,
    SearchInput,
    SearchOutput,
    replace_schematic_text,
    search_schematic,
)
from .shapes import SetShapeInput, SetShapeOutput, set_schematic_shape
from .swap import SwapInput, SwapOutput, swap_schematic_items
from .tables import SetTableInput, SetTableOutput, set_schematic_table
from .text_items import SetTextInput, SetTextOutput, set_schematic_text_item


def _writer(
    handler: Callable[[Any, Any], Awaitable[ToolOutput]],
    input: type[ToolInput],
    output: type[ToolOutput],
    description: str,
    *,
    destructive: bool = False,
    idempotent: bool = True,
    aliases: tuple[str, ...] = (),
) -> ToolSpec:
    return ToolSpec(
        name=handler.__name__,  # type: ignore[attr-defined]
        description=description,
        input=input,
        output=output,
        handler=handler,
        mode_class="write",
        access="write-file",
        destructive=destructive,
        idempotent=idempotent,
        aliases=aliases,
    )


TOOLSET = Toolset(
    name="sch_edit",
    domain="schematic",
    description="Place, inspect, edit, move, replace and number schematic symbols; texts, "
    "rectangles and deleting.",
    tools=(
        _writer(
            add_schematic_component,
            AddComponentInput,
            AddComponentOutput,
            "Place one library symbol, or one unit of a symbol with several, on a sheet.",
            idempotent=False,
        ),
        _writer(
            batch_add_schematic_components,
            BatchAddInput,
            BatchAddOutput,
            "Place many library symbols on one sheet with a single write.",
            idempotent=False,
            aliases=("batch_place_components", "batch_add_components"),
        ),
        _writer(
            delete_schematic_component,
            DeleteComponentInput,
            DeleteComponentOutput,
            "Delete components by designator, with the no-connect flags on their pins. Wires "
            "stay. There is no backup.",
            destructive=True,
            aliases=("batch_delete_schematic_components",),
        ),
        _writer(
            edit_schematic_component,
            EditComponentInput,
            EditComponentOutput,
            "Change the fields, designator, attributes, body style or pin functions of a "
            "component on all its units, or move its texts.",
        ),
        _writer(
            batch_edit_schematic_components,
            BatchEditInput,
            BatchEditOutput,
            "Edit many components in a single write. Designators can be swapped.",
        ),
        _writer(
            set_schematic_component_property,
            SetPropertyInput,
            SetPropertyOutput,
            "Add or change one field, such as MPN or Group, on every unit of one or several "
            "components.",
            aliases=(
                "add_component_annotation",
                "group_components",
                "set_schematic_component_group",
            ),
        ),
        _writer(
            remove_schematic_component_property,
            RemovePropertyInput,
            RemovePropertyOutput,
            "Delete one custom field from every unit of a component.",
            destructive=True,
        ),
        ToolSpec(
            name="get_schematic_component",
            description="Read the fields, attributes, placement and designators of one component "
            "with all its placed units.",
            input=GetComponentInput,
            output=GetComponentOutput,
            handler=get_schematic_component,
        ),
        ToolSpec(
            name="list_schematic_components",
            description="List every symbol placed on a sheet, also power symbols and flags.",
            input=ListComponentsInput,
            output=ListComponentsOutput,
            handler=list_schematic_components,
        ),
        _writer(
            move_schematic_component,
            MoveComponentInput,
            MoveComponentOutput,
            "Move a component, to a position or by an offset. Its wiring follows unless "
            "wire_mode is detach.",
            aliases=("move_connected",),
        ),
        _writer(
            batch_move_schematic_components,
            BatchMoveInput,
            GroupOutput,
            "Move several components by one offset. Wiring between them travels as it is.",
            idempotent=False,
            aliases=("bulk_move_schematic_components",),
        ),
        _writer(
            move_schematic_region,
            MoveRegionInput,
            MoveRegionOutput,
            "Move everything inside a box by an offset.",
            idempotent=False,
            aliases=("move_region",),
        ),
        _writer(
            rotate_schematic_component,
            RotateComponentInput,
            RotateComponentOutput,
            "Set the rotation of a component and optionally its mirroring. Its wiring follows "
            "unless wire_mode is detach.",
        ),
        _writer(
            annotate_schematic,
            AnnotateInput,
            AnnotateOutput,
            "Number the components of a sheet or design as KiCad's Annotate does, or clear "
            "their numbers.",
        ),
        ToolSpec(
            name="get_schematic_pin_locations",
            description="Get the exact position and direction of every pin of one or several "
            "components.",
            input=PinLocationsInput,
            output=PinLocationsOutput,
            handler=get_schematic_pin_locations,
            aliases=("batch_get_schematic_pin_locations",),
        ),
        _writer(
            replace_schematic_symbol,
            ReplaceSymbolInput,
            ReplaceSymbolOutput,
            "Give a component another library symbol. Its designator, position and edited "
            "fields stay. Refused if connected pins would move.",
            aliases=("replace_component", "replace_schematic_component"),
        ),
        _writer(
            update_symbols_from_library,
            UpdateSymbolsInput,
            UpdateSymbolsOutput,
            "Bring the symbol definitions in sheets up to date with the libraries. Plans first; "
            "apply with dry_run false and the plan_revision.",
            aliases=("update_symbol_from_library",),
        ),
        _writer(
            set_embedded_symbol_property,
            SetEmbeddedPropertyInput,
            SetEmbeddedPropertyOutput,
            "Set a property on the copy of a library symbol that a sheet embeds, not on placed "
            "components.",
            aliases=("add_library_symbol_property",),
        ),
        _writer(
            remap_symbol_lib_ids,
            RemapInput,
            RemapOutput,
            "Point placed symbols to other library ids by a map of old to new, for example "
            "after an import.",
            aliases=("replace_instance_lib_ids",),
        ),
        _writer(
            add_schematic_text,
            AddTextInput,
            AddTextOutput,
            "Add a text without electrical meaning to a sheet.",
            idempotent=False,
        ),
        ToolSpec(
            name="list_schematic_texts",
            description="List the free texts of a sheet.",
            input=ListTextsInput,
            output=ListTextsOutput,
            handler=list_schematic_texts,
        ),
        ToolSpec(
            name="list_schematic_rectangles",
            description="List the rectangles drawn on a sheet.",
            input=SheetInput,
            output=ListRectanglesOutput,
            handler=list_schematic_rectangles,
        ),
        _writer(
            set_schematic_rectangle,
            SetRectangleInput,
            SetRectangleOutput,
            "Draw a rectangle on a sheet, or change or delete one by its UUID.",
            destructive=True,
            idempotent=False,
        ),
        _writer(
            set_schematic_table,
            SetTableInput,
            SetTableOutput,
            "Create, edit or delete a table on a sheet: cell texts, column widths, row heights, "
            "merged cells, borders and a header row; or save a table as CSV.",
            destructive=True,
        ),
        _writer(
            copy_schematic_items,
            CopyInput,
            CopyOutput,
            "Copy symbols, wires, labels, texts, graphics and sheet boxes to the same or another "
            "sheet at an offset, keeping, resetting or renumbering designators.",
            idempotent=False,
        ),
        _writer(
            assign_footprints,
            AssignInput,
            AssignOutput,
            "Suggest footprints for symbols from their footprint filters, pin counts, libraries "
            "and .equ files, set chosen footprints on every unit, or import a .cmp file.",
        ),
        _writer(
            delete_schematic_items,
            DeleteItemsInput,
            DeleteItemsOutput,
            "Delete wires, labels, texts and other items by UUID and components by designator. "
            "There is no backup.",
            destructive=True,
            aliases=("batch_delete",),
        ),
        _writer(
            set_schematic_text_item,
            SetTextInput,
            SetTextOutput,
            "Create a free text or a framed text box, or change or delete one by its UUID.",
            destructive=True,
        ),
        _writer(
            set_schematic_shape,
            SetShapeInput,
            SetShapeOutput,
            "Draw a polyline, circle, arc, bezier curve or rule area, or change or delete one by "
            "its UUID. Rectangles have set_schematic_rectangle.",
            destructive=True,
        ),
        _writer(
            set_schematic_image,
            SetImageInput,
            SetImageOutput,
            "Embed a bitmap image in a sheet, or move, scale, replace or delete one by its UUID.",
            destructive=True,
        ),
        _writer(
            set_schematic_group,
            SetGroupInput,
            SetGroupOutput,
            "List, create, change or dissolve groups of items on a sheet. Needs the KiCad 10 "
            "format, except for list.",
        ),
        _writer(
            restyle_schematic_items,
            RestyleInput,
            RestyleOutput,
            "Change line widths, colours, fonts, text sizes or junction diameters of many items, "
            "chosen by UUID or by kind.",
        ),
        _writer(
            repeat_schematic_item,
            RepeatInput,
            RepeatOutput,
            "Copy an item several times at a fixed pitch and count the last number of its text "
            "on, or only count its own text on.",
            idempotent=False,
        ),
        _writer(
            align_schematic_items,
            AlignInput,
            AlignOutput,
            "Line up components and other items on an edge or centre line, or spread them "
            "evenly. Their wiring follows.",
        ),
        _writer(
            swap_schematic_items,
            SwapInput,
            SwapOutput,
            "Swap two items' positions, the labels on two pins or units, or two pins or units "
            "of one part, and report how the nets change.",
            idempotent=False,
        ),
        ToolSpec(
            name="search_schematic",
            description="Find text in designators, values, fields, labels, texts, pins, nets or "
            "sheet names, on a sheet or across its design, or pick items by UUID or region and "
            "copy them as text.",
            input=SearchInput,
            output=SearchOutput,
            handler=search_schematic,
        ),
        _writer(
            replace_schematic_text,
            ReplaceInput,
            ReplaceOutput,
            "Replace text in values, fields, labels, texts or designators, on a sheet or across "
            "its design. Plans first; apply with dry_run false and the plan_revision.",
            idempotent=False,
        ),
    ),
)
