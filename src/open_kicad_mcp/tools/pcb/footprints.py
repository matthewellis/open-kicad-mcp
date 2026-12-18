# SPDX-License-Identifier: Apache-2.0
"""The ``pcb_footprints`` toolset. More tools can be added as further tuples of specs."""

from __future__ import annotations

from typing import Any

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import board_reannotate as reannotating
from . import footprint_edit as editing
from . import footprint_graphics as graphics
from . import footprint_library as library
from . import footprint_move as moving
from . import footprint_pad as pad
from . import footprint_place as placing
from . import footprint_query as query
from . import footprint_sync as sync


def _read(name: str, description: str, *aliases: str) -> ToolSpec:
    return _spec(name, description, query, aliases=aliases)


def _write(
    name: str,
    description: str,
    module: Any,
    *aliases: str,
    destructive: bool = False,
    idempotent: bool = True,
) -> ToolSpec:
    """A change made in KiCad when it has the board open, otherwise in the file."""
    return _spec(
        name,
        description,
        module,
        aliases=aliases,
        mode_class="write",
        access="write-live",
        destructive=destructive,
        idempotent=idempotent,
    )


def _spec(name: str, description: str, module: Any, **options: Any) -> ToolSpec:
    """``do_it`` in ``module``, with its ``DoItInput`` and ``DoItOutput``."""
    models = "".join(word.capitalize() for word in name.split("_"))
    return ToolSpec(
        name=name,
        description=description,
        input=getattr(module, f"{models}Input"),
        output=getattr(module, f"{models}Output"),
        handler=getattr(module, name),
        **options,
    )


FOOTPRINT_TOOLS: tuple[ToolSpec, ...] = (
    _write(
        "reannotate_board",
        "Renumber footprint references by where the footprints are on the board, and write the "
        "same references into the schematic as one change. Plans first; pass dry_run false with "
        "the plan_revision to apply.",
        reannotating,
        destructive=True,
    ),
    _write(
        "place_footprint",
        "Place a library footprint on the board. It has no link to the schematic; use "
        "update_pcb_from_schematic for parts of the schematic.",
        placing,
        "place_component",
        idempotent=False,
    ),
    _write(
        "move_footprint",
        "Move one footprint to a position, by a distance, or relative to another footprint or "
        "point. Can also set its rotation. Tracks stay where they are.",
        moving,
        "move_component",
    ),
    _write(
        "rotate_footprint",
        "Set the absolute rotation of one footprint about its anchor.",
        moving,
        "rotate_component",
    ),
    _write(
        "flip_footprint",
        "Put a footprint on the front or the back, mirrored about its anchor. Does nothing when "
        "it is already on that side.",
        moving,
        "flip_component",
    ),
    _write(
        "set_footprint_placements",
        "Set the position, rotation and side of several footprints at once: all of them or none.",
        moving,
        "set_component_placements",
        "batch_move_components",
    ),
    _write(
        "delete_footprint",
        "Delete one footprint. Tracks, vias and zones that were connected to it stay.",
        moving,
        "delete_component",
        destructive=True,
        idempotent=False,
    ),
    _write(
        "edit_footprint",
        "Change the reference, value, other fields or lock of one footprint. The schematic is "
        "not changed.",
        editing,
        "edit_component",
    ),
    _write(
        "set_footprint_attributes",
        "Set the mounting type, inclusion flags, design rule overrides and jumper pads of one or "
        "more footprints. What is not given stays.",
        editing,
        "set_footprint_type",
    ),
    _read(
        "find_footprint",
        "Find placed footprints by reference, value or library id. All given criteria must match.",
        "find_component",
    ),
    _read(
        "list_footprints",
        "List the footprints of a board, or those on one side or in a rectangle.",
        "get_component_list",
    ),
    _read(
        "get_footprint_properties",
        "Read everything about one placed footprint except its pads: place, fields, attributes, "
        "schematic link, group and size.",
        "get_component_properties",
    ),
    _read(
        "get_footprint_geometry",
        "Measure footprints: separate boxes for the body, pads, courtyard, keepouts, fabrication "
        "layer, silkscreen and text. Text boxes are estimates.",
        "get_component_geometry",
    ),
    _read(
        "get_footprint_pads",
        "Read the pads of one footprint, several or all: position, shape, layers, drill and net. "
        "Can add copper outlines.",
        "get_component_pads",
        "get_pads",
    ),
    _read(
        "get_pad",
        "Read one pad by its footprint and pad number.",
        "get_pad_position",
    ),
    _read("get_net_pads", "Read every pad on a net."),
    _write(
        "place_footprint_array",
        "Place copies of a library footprint in a grid or on a circle: all of them or none.",
        placing,
        "place_component_array",
        idempotent=False,
    ),
    _write(
        "align_footprints",
        "Line footprints up on a common x or y, and optionally space them out along the other "
        "axis.",
        moving,
        "align_components",
    ),
    _write(
        "duplicate_footprint",
        "Copy a placed footprint one or more times. The copies keep its nets and have no link to "
        "the schematic.",
        placing,
        "duplicate_component",
        idempotent=False,
    ),
    _write(
        "group_footprints",
        "Put footprints in a new named KiCad group.",
        editing,
        "group_components",
        idempotent=False,
    ),
    _write(
        "set_footprint_field_visibility",
        "Show or hide the reference, value or another field on many footprints at once.",
        editing,
    ),
    _write(
        "set_footprint_field_position",
        "Move or restyle the text of one footprint field without moving the footprint.",
        editing,
        "move_footprint_text",
    ),
    _write(
        "edit_placed_pad",
        "Change one pad of a placed footprint: shape, size, hole, padstack, thermal relief, "
        "overrides, teardrop or net. Can also swap its net with another pad.",
        pad,
    ),
    _write(
        "replace_footprint",
        "Exchange a placed footprint for another library footprint. Place, side, fields, nets by "
        "pad number and the schematic link stay.",
        library,
        "replace_component",
        destructive=True,
    ),
    _write(
        "update_footprints_from_library",
        "Bring placed footprints up to date with their library. Plans by default; apply with the "
        "plan_revision of the dry run.",
        library,
        destructive=True,
    ),
    _spec(
        "list_placed_footprint_graphics",
        "List the lines, arcs, circles, rectangles, polygons and texts inside one placed "
        "footprint, in its own frame.",
        graphics,
        aliases=("list_board_footprint_graphics",),
    ),
    _write(
        "edit_placed_footprint_graphic",
        "Give one polygon inside a placed footprint new corners. Its layer, width and fill stay.",
        graphics,
        "edit_board_footprint_graphic",
    ),
    _write(
        "set_placed_footprint_models",
        "Inspect, add, replace or remove the 3D models of placed footprints. Index edits need the "
        "models_revision of inspect.",
        graphics,
        "add_component_3d_model",
        idempotent=False,
    ),
    _write(
        "update_pcb_from_schematic",
        "Bring the board in line with the saved schematic: footprints, references, values, "
        "fields, links and pad nets. Plans by default; apply with the plan_revision of the dry "
        "run. Can create the board.",
        sync,
        "sync_schematic_to_board",
        "create_board_from_schematic",
        destructive=True,
    ),
    _spec(
        "backannotate_footprints",
        "Copy the board's footprint ids into the Footprint fields of the schematic symbols, by "
        "reference. Plans by default; apply with the plan_revision of the dry run.",
        sync,
        mode_class="write",
        access="write-file",
        idempotent=True,
    ),
)

PCB_FOOTPRINTS = Toolset(
    name="pcb_footprints",
    domain="pcb",
    description="Placing, moving, flipping, editing and inspecting footprints and their pads.",
    tools=FOOTPRINT_TOOLS,
)
