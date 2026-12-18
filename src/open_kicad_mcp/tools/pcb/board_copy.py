# SPDX-License-Identifier: Apache-2.0
"""copy_board_items: Copy with Reference, Paste Special and Append Board."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, read_board
from open_kicad_mcp.kicad.board.copying import Copied, copy_items, select, transform
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.board.planned import PlannedInput, PlannedOutput, edit_planned
from open_kicad_mcp.kicad.board.schemas import XY
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput

from .board_bulk import Region

Kind = Literal[
    "footprint",
    "track",
    "arc",
    "via",
    "zone",
    "rule_area",
    "graphic",
    "text",
    "dimension",
    "barcode",
    "point",
    "reference_image",
    "table",
]


class Selection(ToolInput):
    """Exactly one way of choosing."""

    uuids: Annotated[list[str] | None, Field(min_length=1)] = None
    region: Annotated[Region | None, Field(description="Items fully inside.")] = None
    kinds: Annotated[list[Kind] | None, Field(min_length=1, description="With region.")] = None
    references: Annotated[
        list[str] | None,
        Field(min_length=1, description="Footprints only; their tracks are not included."),
    ] = None
    all: bool = False


class CopyBoardItemsInput(PlannedInput):
    source_board: Annotated[
        str | None, Field(description="Another .kicad_pcb to append from. Default: board.")
    ] = None
    selection: Selection
    offset: XY | None = None
    reference_point: Annotated[
        XY | None, Field(description="With place_at, or the turn's centre.")
    ] = None
    place_at: XY | None = None
    rotation: Annotated[float, Field(allow_inf_nan=False, description="Degrees.")] = 0
    net_map: Annotated[
        dict[str, str] | None, Field(description="{source net: target net}; others keep names.")
    ] = None
    references: Literal["keep", "reset", "increment"] = "increment"
    include_zones: bool = True
    include_groups: bool = True


class CopyPlan(Record):
    counts: dict[str, int]
    reference_renames: list[dict[str, str]]
    nets_created: list[str]
    conflicts: list[dict[str, str]]


class CopyBoardItemsOutput(PlannedOutput):
    plan: CopyPlan
    uuid_map: Annotated[
        dict[str, str] | None, Field(description="{source uuid: copy uuid}. Null on a dry run.")
    ]


def point(xy: XY | None) -> tuple[float, float] | None:
    return None if xy is None else (xy.x, xy.y)


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _check(args: CopyBoardItemsInput) -> None:
    chosen = args.selection
    ways = [
        chosen.uuids is not None,
        chosen.region is not None,
        chosen.references is not None,
        chosen.all,
    ]
    if sum(ways) != 1:
        raise _bad("selection", "one_of", "Choose by one of uuids, region, references, all.")
    if chosen.kinds is not None and chosen.region is None:
        raise _bad("selection.kinds", "wrong_arguments", "kinds go with region.")
    if args.place_at is not None and args.reference_point is None:
        raise _bad("reference_point", "missing", "place_at needs reference_point.")
    if args.place_at is not None and args.offset is not None:
        raise _bad("offset", "one_of", "Give offset, or reference_point with place_at.")


async def copy_board_items(args: CopyBoardItemsInput, ctx: ToolContext) -> CopyBoardItemsOutput:
    _check(args)
    other: BoardDoc | None = None
    target = resolve_path(args.board, ctx.settings)
    if args.source_board is not None and resolve_path(args.source_board, ctx.settings) != target:
        other = (await read_board(ctx, args.source_board, "auto")).board
    chosen = args.selection
    region = chosen.region.box if chosen.region else None
    results: list[Copied] = []

    def plan(edit: BoardEdit) -> dict[str, object]:
        source = other or edit.board
        picked = select(
            source,
            uuids=chosen.uuids,
            region=region,
            kinds=chosen.kinds,
            references=chosen.references,
        )
        if not picked:
            raise _bad("selection", "empty_selection", "The selection holds nothing to copy.")
        move = transform(
            picked,
            offset=point(args.offset),
            reference_point=point(args.reference_point),
            place_at=point(args.place_at),
            rotation=args.rotation,
        )
        done = copy_items(
            edit,
            source,
            picked,
            move=move,
            net_map=args.net_map or {},
            references=args.references,
            include_zones=args.include_zones,
            include_groups=args.include_groups,
        )
        results.append(done)
        return done.plan

    outcome = await edit_planned(ctx, args, plan, operation="copy_board_items")
    done = results[-1]
    if done.footprints:
        ctx.warn(
            "unlinked_copies",
            "The copied footprints have no link to the schematic. update_pcb_from_schematic may "
            "link or delete them later.",
        )
    if done.plan["counts"].get("zone"):
        ctx.warn("zones_need_refill", "The copied zones are not filled. Fill the zones.")
    return CopyBoardItemsOutput(
        plan=CopyPlan(**done.plan),
        uuid_map=None if args.dry_run else done.uuid_map,
        **outcome.fields(),
    )
