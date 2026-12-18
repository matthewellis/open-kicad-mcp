# SPDX-License-Identifier: Apache-2.0
"""``add_mounting_hole``."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, board_path, edit_board, facts_of, item_id
from open_kicad_mcp.kicad.board.footprint_model import reference_of, words_of
from open_kicad_mcp.kicad.board.footprints import instantiate
from open_kicad_mcp.kicad.board.geometry import to_nm
from open_kicad_mcp.kicad.board.holes import STOCK_HOLES, generated_hole
from open_kicad_mcp.kicad.board.placing import board_libraries, new_reference
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
)
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.server import ToolContext


class AddMountingHoleInput(BoardEditInput):
    x: Millimetres
    y: Millimetres
    drill: Annotated[PositiveMm, Field(description="Hole diameter (mm).")] = 3.2
    plated: bool = False
    pad_diameter: Annotated[
        PositiveMm | None,
        Field(
            description="Copper and mask diameter (mm). By default the drill when unplated, and "
            "1 mm more when plated."
        ),
    ] = None
    geometry: Annotated[
        Literal["auto", "library", "generated"],
        Field(
            description="library: KiCad's stock footprint for the drill. generated: a footprint "
            "made for these sizes, without a library link. auto: library when there is one."
        ),
    ] = "auto"
    footprint: Annotated[
        str | None,
        Field(
            description="Place this Library:Footprint instead; drill, plated and pad_diameter are "
            "then ignored."
        ),
    ] = None
    reference: Annotated[
        str | None, Field(min_length=1, description="By default the next free H<n>.")
    ] = None


class AddMountingHoleOutput(BoardEditOutput):
    reference: str
    uuid: str
    x: float
    y: float
    drill: float | None
    plated: bool | None
    pad_diameter: float | None
    footprint: str | None
    geometry: Literal["library", "generated"]
    geometry_note: str | None


def _invalid(message: str, field: str, reason: str, **extra: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **extra)


async def _choose(
    args: AddMountingHoleInput, ctx: ToolContext
) -> tuple[Node, str | None, str | None]:
    """The footprint to place, its library id, and why it is not the stock one (A-PCB-11)."""
    libraries = await board_libraries(ctx, board_path(ctx, args.board))
    if args.footprint is not None:
        if args.geometry == "generated":
            raise _invalid(
                "A named footprint cannot be generated.", "geometry", "conflicting_arguments"
            )
        return parse_file(libraries.footprint_file(args.footprint)).root, args.footprint, None

    diameter = args.pad_diameter or args.drill + (1 if args.plated else 0)
    if to_nm(args.drill) == 0:
        raise _invalid("The drill rounds to 0.", "drill", "too_small")
    if to_nm(diameter) < to_nm(args.drill):
        raise _invalid(
            "pad_diameter cannot be smaller than the drill.", "pad_diameter", "pad_below_drill"
        )
    stock = STOCK_HOLES.get(round(args.drill, 6))
    if args.plated or to_nm(diameter) != to_nm(args.drill):
        stock, field = None, "plated" if args.plated else "pad_diameter"
        note = "The stock footprints are unplated and have no copper around the hole."
    else:
        field = "drill"
        note = f"KiCad has no stock mounting hole with a {args.drill:g} mm drill."
    if args.geometry == "library" and stock is None:
        raise _invalid(
            note,
            field,
            "no_stock_footprint",
            supported_drills=list(STOCK_HOLES),
            hint="Use geometry auto or generated, or name a footprint.",
        )
    if args.geometry != "generated" and stock is not None:
        try:
            return parse_file(libraries.footprint_file(stock)).root, stock, None
        except OkmError as exc:
            if args.geometry == "library":
                raise
            note = f"{stock} could not be used: {exc.message}"
    hole = generated_hole(args.drill, diameter, plated=args.plated)
    return hole, None, None if args.geometry == "generated" else note


def number(pad: Node, head: str) -> float | None:
    """The first size in a part of a pad; for a slot, its first side."""
    return next((float(w) for w in words_of(pad.find(head)) if w != "oval"), None)


async def add_mounting_hole(args: AddMountingHoleInput, ctx: ToolContext) -> AddMountingHoleOutput:
    library, lib_id, note = await _choose(args, ctx)

    def plan(edit: BoardEdit) -> Node:
        reference = new_reference(edit.board, args.reference, "H")
        return edit.add(
            *instantiate(library, edit, lib_id=lib_id, reference=reference, at=(args.x, args.y))
        )

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="add_mounting_hole",
        expected_revision=args.expected_revision,
    )
    placed = result.item(result.value)
    x, y = facts_of(placed)["position"]
    hole = next((p for p in placed.find_all("pad") if p.find("drill") is not None), None)
    sizes = [number(hole, head) for head in ("drill", "size")] if hole is not None else []
    drill, pad_diameter = sizes or (None, None)
    return AddMountingHoleOutput(
        reference=reference_of(placed),
        uuid=item_id(placed) or "",
        x=x,
        y=y,
        drill=drill,
        plated=None if hole is None else hole.get(1) == "thru_hole",
        pad_diameter=pad_diameter,
        footprint=lib_id,
        geometry="generated" if lib_id is None else "library",
        geometry_note=note,
        **result.fields(),
    )
