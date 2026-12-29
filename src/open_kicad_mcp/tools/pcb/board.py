# SPDX-License-Identifier: Apache-2.0
"""The ``pcb_board`` toolset."""

from __future__ import annotations

from typing import Any

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import board_artwork as artwork
from . import board_bulk as bulk
from . import board_copy as copying
from . import board_drawing as drawing
from . import board_graphics as graphics
from . import board_holes as holes
from . import board_import_graphics as import_graphics
from . import board_info as info
from . import board_layers as layers
from . import board_outline as outline
from . import board_reference_image as reference_image
from . import board_render as render
from . import board_search as search
from . import board_settings as settings
from . import board_setup as setup
from . import board_shapes as shapes
from . import board_table as table
from . import board_text_measure as text_measure
from . import board_view as view


def _read(name: str, description: str, module: Any, *aliases: str) -> ToolSpec:
    return _spec(name, description, module, aliases=aliases)


def _live(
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


def _file(name: str, description: str, module: Any, *, destructive: bool = False) -> ToolSpec:
    """A change that KiCad's API does not offer, so the board must be closed."""
    return _spec(
        name,
        description,
        module,
        mode_class="write",
        access="write-file",
        destructive=destructive,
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


PCB_BOARD = Toolset(
    name="pcb_board",
    domain="pcb",
    description="Board outline, layers, stackup, origins, graphics, text, artwork, mounting holes "
    "and pictures of the board.",
    tools=(
        _live(
            "set_board_outline",
            "Make the board outline exactly the given shape, replacing the outline that is there. "
            "Refuses when Edge.Cuts also holds cut-outs, unless clear_all_edge_cuts is true. Use "
            "add_board_outline to add a cut-out.",
            outline,
            "set_board_size",
            "replace_board_outline",
            destructive=True,
        ),
        _live(
            "add_board_outline",
            "Draw one more closed shape on Edge.Cuts, such as a cut-out, a slot or a first "
            "outline. Removes nothing.",
            outline,
            idempotent=False,
        ),
        _read(
            "get_board_info",
            "Summarise a board: title block, page, layers, item counts, outline and thickness.",
            info,
        ),
        _read(
            "get_board_extents",
            "Measure the board outline and everything on the board, as boxes in mm.",
            info,
        ),
        _read(
            "get_layer_list",
            "List the enabled layers of a board with their names, types and ids.",
            info,
        ),
        _file(
            "add_layer",
            "Enable a layer on a board that is closed in KiCad. An inner copper layer also "
            "enables the layers it needs to keep an even count.",
            setup,
        ),
        _live(
            "set_active_layer",
            "Change the active layer in KiCad's PCB editor. Needs the board open in KiCad; the "
            "file is never changed.",
            setup,
        ),
        _read(
            "get_board_stackup",
            "Read the physical stackup, and compare it with a fabricator's stackup when one is "
            "given.",
            info,
            "get_stackup",
        ),
        _file(
            "set_stackup_layer",
            "Change one stackup row of a board that is closed in KiCad: its thickness, and for a "
            "dielectric its material, epsilon_r and loss tangent.",
            setup,
        ),
        _file(
            "set_board_stackup",
            "Set the whole physical stackup of a board that is closed in KiCad in one call: copper "
            "weights, each dielectric's type, thickness, material, epsilon_r, loss tangent and "
            "plies, solder mask thickness, finish, impedance control and edge options, checked "
            "against a board thickness. Plans first; pass dry_run false with the plan_revision "
            "to apply.",
            setup,
        ),
        _live("set_board_origin", "Set the drill/place origin, the grid origin, or both.", setup),
        _read("get_board_origin", "Read the drill/place origin and the grid origin.", info),
        _read(
            "list_board_graphics",
            "List the board's own graphics: lines, arcs, shapes, text, text boxes and "
            "dimensions. Graphics inside footprints are not listed.",
            graphics,
            "list_graphics",
        ),
        _live(
            "update_board_graphic",
            "Change properties of one board graphic, found by its UUID. Refuses a property that "
            "the graphic cannot have.",
            graphics,
            "update_graphic",
        ),
        _live(
            "delete_board_graphics",
            "Delete the board graphics that match every given filter. Use dry_run to see the "
            "matches first.",
            graphics,
            "delete_graphics",
            "delete_graphic",
            "clear_board_outline",
            destructive=True,
        ),
        _live(
            "add_board_text",
            "Add a text or a text box to the board.",
            graphics,
            idempotent=False,
        ),
        _live(
            "import_svg_logo",
            "Draw the filled shapes of an SVG file on the board as polygons, for logos and "
            "artwork. Text and strokes are not drawn; the result says how many were left out.",
            artwork,
            idempotent=False,
        ),
        _live(
            "add_mounting_hole",
            "Place a mounting hole: KiCad's stock footprint for the drill when there is one, "
            "otherwise a generated footprint. Unplated unless plated is true.",
            holes,
            idempotent=False,
        ),
        _read(
            "render_board",
            "Make a picture of the board: a 2D plot of chosen layers, or a 3D view. Shows "
            "unsaved changes when KiCad has the board open.",
            render,
            "get_board_2d_view",
        ),
        _read(
            "get_board_setup",
            "Read the sections of Board Setup: mask and paste, tenting, text and dimension "
            "defaults, finish, teardrops, page, title block and stored plot settings. Layers, "
            "stackup rows and design rules have tools of their own.",
            settings,
        ),
        _file(
            "set_board_setup",
            "Change some values of one Board Setup section. The board must be closed in KiCad, "
            "except for title_block on KiCad 10.",
            settings,
        ),
        _file(
            "set_board_layers",
            "Set up the layers of a board that is closed in KiCad: the copper layer count, other "
            "layers, names and types. Plans first; pass dry_run false with the plan_revision to "
            "apply. Use add_layer for one layer.",
            layers,
            destructive=True,
        ),
        _live(
            "swap_board_layers",
            "Move everything on some layers to other layers, for example to swap In1.Cu and "
            "In2.Cu. Plans first; pass dry_run false with the plan_revision to apply.",
            layers,
            idempotent=False,
        ),
        _live(
            "add_board_graphic",
            "Draw one line, arc, rectangle, circle, polygon, Bezier curve or point on a layer. "
            "Use add_board_outline for the board's edge and add_board_text for text.",
            drawing,
            idempotent=False,
        ),
        _live(
            "add_board_dimension",
            "Add a dimension, a centre mark or a leader with text. Returns the measured value and "
            "the text as shown.",
            drawing,
            idempotent=False,
        ),
        _live(
            "add_board_barcode",
            "Add a barcode, QR code or Data Matrix that KiCad 10 draws from its text.",
            drawing,
            idempotent=False,
        ),
        _live(
            "edit_board_group",
            "Make, change or dissolve a group of board items: add or remove members, rename, "
            "lock, unlock, or link it to a design block.",
            bulk,
        ),
        _live(
            "delete_board_items",
            "Delete every item of the given kinds, optionally only on some layers or nets or in "
            "a region. Locked items and the board outline stay unless asked for. Plans first; "
            "pass dry_run false with the plan_revision to apply.",
            bulk,
            destructive=True,
        ),
        _live(
            "batch_edit_board_items",
            "Change the width, layer, via size or type, or lock of every item that matches a "
            "filter. Plans first; pass dry_run false with the plan_revision to apply.",
            bulk,
        ),
        _live(
            "copy_board_items",
            "Copy items within a board, or append them from another board, with an offset, a turn "
            "and a net mapping. Footprints get new references. Plans first; pass dry_run false "
            "with the plan_revision to apply.",
            copying,
            idempotent=False,
        ),
        _live(
            "transform_board_shapes",
            "Fillet, chamfer, dogbone, extend, merge, subtract, intersect, simplify, heal, offset "
            "or convert board graphics and zones, and cut, merge, copy or add zones like others. "
            "Plans first; pass dry_run false with the plan_revision to apply.",
            shapes,
            destructive=True,
            idempotent=False,
        ),
        _live(
            "set_board_table",
            "Create, edit, delete or export to CSV a board table: your own cells, or a stackup, "
            "board characteristics or drill table generated from the board. KiCad 10 boards; the "
            "board must be closed in KiCad.",
            table,
            idempotent=False,
        ),
        _read(
            "search_board",
            "Find board items by text (references, values, fields, text, nets, pad numbers, group "
            "and zone names), or find what is at a point, nearest first.",
            search,
        ),
        _read(
            "get_board_statistics",
            "Count footprints, pads, vias and holes, and measure the board and copper areas, as "
            "KiCad's Board Statistics does, with the drill table.",
            search,
        ),
        _read(
            "measure_text",
            "Measure a text as KiCad would draw it, to fit it before placing it. Asks a running "
            "KiCad; without one, estimates the stroke font and says so.",
            text_measure,
        ),
        _live(
            "set_board_reference_image",
            "Place, change or delete a reference image on the board: a picture to trace or align "
            "against, which is never plotted. Opacity is stored in the picture itself.",
            reference_image,
            idempotent=False,
        ),
        _live(
            "import_graphics",
            "Import a DXF or SVG drawing as lines, arcs, circles and polygons into a board, a "
            "schematic sheet or a library footprint, for example a mechanical outline on "
            "Edge.Cuts. Text, fills and images in the drawing are listed as skipped.",
            import_graphics,
            idempotent=False,
        ),
        _live(
            "set_board_view",
            "Change what KiCad's PCB editor shows: visible and active layers, flipped view, net "
            "colours, ratsnest, highlight, zoom to items, refresh. Never changes the design. "
            "Needs the board open in KiCad; the result lists what KiCad could not apply.",
            view,
        ),
    ),
)
