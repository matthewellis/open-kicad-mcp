# SPDX-License-Identifier: Apache-2.0
"""check_courtyard_overlaps, check_placement_clearance and get_ratsnest: reads only."""

from __future__ import annotations

import math
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.kicad.board import Box
from open_kicad_mcp.kicad.board.contact import gap
from open_kicad_mcp.kicad.board.footprint_geometry import Extents, extents_of
from open_kicad_mcp.kicad.board.routing import zone_layers
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.placement.parts import Part, area, kicad_overlap, overlap, yard_overlap
from open_kicad_mcp.kicad.placement.ratsnest import End, ratsnest
from open_kicad_mcp.kicad.placement.score import board_region
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .common import (
    BoxRecord,
    Region,
    XYPoint,
    box_record,
    pairs_with,
    pick,
    read_layout,
    selected,
)

Side = Literal["left", "right", "top", "bottom"]
Margin = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]


# check_courtyard_overlaps -----------------------------------------------------------------------


class VirtualPlace(ToolInput):
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)
    rotation: float | None = Field(None, allow_inf_nan=False, description="Default: as it is.")


class CheckCourtyardOverlapsInput(BoardReadInput):
    positions: dict[str, VirtualPlace] | None = Field(
        None, description="Check these parts as if they were here. The board is not changed."
    )
    references: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="Check only these parts, against every part on the board. Default: all.",
        ),
    ] = None
    margin: Margin = Field(0, description="Grow every courtyard box by this much, in mm.")
    include_boundary: bool = True
    outline: Region | None = Field(None, description="Default: the board, if it is a rectangle.")


class CourtyardOverlap(Record):
    a: str
    b: str
    overlap_x: float
    overlap_y: float
    overlap_area: float
    intersection: BoxRecord
    kicad_reports: bool = Field(
        description="Whether KiCad's DRC reports these courtyards: their real outlines, without "
        "the margin. False where only the boxes overlap or a part has no closed courtyard."
    )


class BoundaryViolation(Record):
    reference: str
    bbox: BoxRecord
    exceeds: dict[Side, float] = Field(description="How far, in mm, past each side that it passes.")


class CourtyardSummary(Record):
    checked: int
    overlap_count: int
    boundary_violation_count: int
    margin: float
    virtual_placements: int
    outline: BoxRecord | None
    outline_shape: Literal["rectangular", "unproven", "missing"]
    boundary_checked: bool
    boundary_note: str | None = None


class CheckCourtyardOverlapsOutput(BoardReadOutput):
    overlaps: list[CourtyardOverlap]
    boundary_violations: list[BoundaryViolation]
    summary: CourtyardSummary


async def check_courtyard_overlaps(
    args: CheckCourtyardOverlapsInput, ctx: ToolContext
) -> CheckCourtyardOverlapsOutput:
    read, layout = await read_layout(ctx, args.board, args.board_source)
    places = args.positions or {}
    parts = pick(layout, list(places), "positions")
    layout = layout.moved(
        {
            part.uuid: ((p.x, p.y), p.rotation)
            for part, p in zip(parts, places.values(), strict=True)
        }
    )
    everything = [p for p in layout.parts if not p.is_point]
    parts = [p for p in selected(layout, args.references) if not p.is_point]
    found: list[CourtyardOverlap] = []
    for a, b in pairs_with(everything, parts):
        if (shared := yard_overlap(a, b, args.margin)) is None:
            continue
        found.append(
            CourtyardOverlap(
                a=a.reference,
                b=b.reference,
                overlap_x=round(shared.width, 3),
                overlap_y=round(shared.height, 3),
                overlap_area=round(area(shared), 4),
                intersection=box_record(shared),
                kicad_reports=kicad_overlap(a, b),
            )
        )
    region, shape = board_region(layout)
    note = None
    if args.outline is not None:
        region = args.outline.box("outline")
    elif region is None:
        note = f"The board outline is {shape}, so containment was not checked."
    if not args.include_boundary:
        region, note = None, "include_boundary is false."
    boundary = [v for p in parts if region and (v := _outside(p, region, args.margin))]
    return CheckCourtyardOverlapsOutput(
        overlaps=found,
        boundary_violations=boundary,
        summary=CourtyardSummary(
            checked=len(parts),
            overlap_count=len(found),
            boundary_violation_count=len(boundary),
            margin=args.margin,
            virtual_placements=len(places),
            outline=box_record(region) if region else None,
            outline_shape=shape,
            boundary_checked=region is not None,
            boundary_note=note,
        ),
        **read.fields(),
    )


def _outside(part: Part, region: Box, margin: float) -> BoundaryViolation | None:
    box = part.box.grown(margin)
    beyond: dict[Side, float] = {
        "left": region.x_min - box.x_min,
        "right": box.x_max - region.x_max,
        "top": region.y_min - box.y_min,
        "bottom": box.y_max - region.y_max,
    }
    exceeds: dict[Side, float] = {k: round(v, 3) for k, v in beyond.items() if v > 1e-6}
    if not exceeds:
        return None
    return BoundaryViolation(reference=part.reference, bbox=box_record(box), exceeds=exceeds)


# check_placement_clearance ----------------------------------------------------------------------

Check = Literal[
    "body_overlap",
    "courtyard_overlap",
    "silk_overlap",
    "text_overlap",
    "keepout_violation",
    "pad_clearance",
]
CHECKS: tuple[Check, ...] = (
    "body_overlap",
    "courtyard_overlap",
    "silk_overlap",
    "text_overlap",
    "keepout_violation",
    "pad_clearance",
)


class CheckPlacementClearanceInput(BoardReadInput):
    references: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="Check only these parts, against every part on the board. Default: all.",
        ),
    ] = None
    margin: Margin = Field(0, description="Grow body, courtyard, silk, text and keep-out boxes.")
    pad_clearance: Margin = Field(0, description="Grow each part's box around its pads.")
    checks: Annotated[list[Check], Field(min_length=1)] = list(CHECKS)
    same_side_only: bool = Field(
        True,
        description="Skip parts on opposite sides, except through-hole bodies and keep-outs.",
    )


class ClearanceViolation(Record):
    type: Check
    a: str
    b: str
    intersection: BoxRecord
    copper_gap: float | None = Field(
        None,
        description="pad_clearance only: the smallest distance between pads of different nets "
        "of the two parts, which is what KiCad's clearance check measures.",
    )


class CheckPlacementClearanceOutput(BoardReadOutput):
    clear: bool
    violation_count: int
    summary: dict[str, int]
    violations: list[ClearanceViolation]
    notes: list[str]


async def check_placement_clearance(
    args: CheckPlacementClearanceInput, ctx: ToolContext
) -> CheckPlacementClearanceOutput:
    read, layout = await read_layout(ctx, args.board, args.board_source)
    parts = selected(layout, args.references)
    layers = read.board.layers
    extents: dict[int, Extents] = {}
    wanted = set(args.checks)
    found: list[ClearanceViolation] = []
    for a, b in pairs_with(layout.parts, parts):
        for part in (a, b):
            if id(part) not in extents:
                extents[id(part)] = extents_of(part.node, layers)
        same = a.side == b.side
        if args.same_side_only and not same:
            through = any(pad.through for p in (a, b) for pad in p.pads)
            kinds = {"keepout_violation"} | ({"body_overlap"} if through else set())
        else:
            kinds = set(CHECKS)
        ea, eb = extents[id(a)], extents[id(b)]
        for check in CHECKS:
            if check in wanted & kinds:
                shared = _test(check, ea, eb, args.margin, args.pad_clearance)
                if shared is not None:
                    copper = _copper_gap(a, b) if check == "pad_clearance" else None
                    found.append(
                        ClearanceViolation(
                            type=check,
                            a=a.reference,
                            b=b.reference,
                            intersection=box_record(shared),
                            copper_gap=copper,
                        )
                    )
    notes = [
        (
            "Boxes are compared, not shapes, so turned or interleaved parts can be reported "
            "although they are clear. This is no copper DRC: use run_drc for that."
        )
    ]
    return CheckPlacementClearanceOutput(
        clear=not found,
        violation_count=len(found),
        summary=dict(sorted(Counter(v.type for v in found).items())),
        violations=found,
        notes=notes,
        **read.fields(),
    )


def _test(check: Check, a: Extents, b: Extents, margin: float, pads: float) -> Box | None:
    def both(x: Box | None, y: Box | None, by: float) -> Box | None:
        return overlap(x.grown(by), y.grown(by)) if x and y else None

    if check == "keepout_violation":
        return both(a.keepout, b.body, margin) or both(b.keepout, a.body, margin)
    if check == "pad_clearance":
        return both(a.pads, b.pads, pads)
    name = check.removesuffix("_overlap")
    return both(getattr(a, name), getattr(b, name), margin)


def _copper_gap(a: Part, b: Part) -> float | None:
    best = math.inf
    for pa, na in zip(a.pads, a.nets, strict=True):
        for pb, nb in zip(b.pads, b.nets, strict=True):
            if na and na == nb:
                continue
            for layer in pa.layers & pb.layers:
                best = min(best, gap(pa.shape(layer), pb.shape(layer)))
    return round(max(best, 0.0), 4) if math.isfinite(best) else None


# get_ratsnest -----------------------------------------------------------------------------------


class GetRatsnestInput(BoardReadInput):
    nets: Annotated[list[str] | None, Field(min_length=1, description="Exact names.")] = None
    max_pads_per_net: int = Field(128, ge=2, le=100_000)
    consider_copper: bool = Field(
        False, description="Count pads already joined by tracks and vias of their net as joined."
    )


class PadEnd(Record):
    """A pad, or with consider_copper a point of copper that reaches no pad."""

    reference: str | None
    pad: str | None
    item: Literal["pad", "track", "arc", "via", "graphic"]


class Segment(Record):
    start_pad: PadEnd = Field(serialization_alias="from")
    to: PadEnd
    start: XYPoint
    end: XYPoint
    dx: float
    dy: float
    length: float
    angle: float


class NetRatsnest(Record):
    net: str
    pad_count: int
    segment_count: int | None = None
    estimated_length: float | None = None
    segments: list[Segment] | None = None
    skipped: bool | None = None
    reason: Literal["too_many_pads"] | None = None


class GetRatsnestOutput(BoardReadOutput):
    net_count: int
    segment_count: int
    estimated_length: float
    nets: list[NetRatsnest]
    copper_considered: bool


async def get_ratsnest(args: GetRatsnestInput, ctx: ToolContext) -> GetRatsnestOutput:
    read = (await read_layout(ctx, args.board, args.board_source))[0]
    board = read.board
    if args.nets is not None:
        known = board.net_names()
        if missing := [n for n in args.nets if n not in known]:
            ctx.warn("net_not_found", f"The board has no net {', '.join(missing)}.")
    found = ratsnest(board, args.nets, args.max_pads_per_net, consider_copper=args.consider_copper)
    listed: list[NetRatsnest] = []
    for net in found:
        if net.wires is None:
            listed.append(
                NetRatsnest(
                    net=net.net, pad_count=net.pad_count, skipped=True, reason="too_many_pads"
                )
            )
            continue
        segments = [_segment(w.start, w.end) for w in net.wires]
        listed.append(
            NetRatsnest(
                net=net.net,
                pad_count=net.pad_count,
                segment_count=len(segments),
                estimated_length=round(sum(s.length for s in segments), 3),
                segments=segments,
            )
        )
    if args.consider_copper:
        zoned = sorted(
            {
                name
                for z in board.root.find_all("zone")
                if (name := board.net_of(z)) and zone_layers(z)
            }
            & {n.net for n in found}
        )
        if zoned:
            ctx.warn(
                "zones_not_considered",
                f"Copper zones of {', '.join(zoned)} were not counted, so KiCad may show fewer "
                "unrouted connections for them.",
            )
    return GetRatsnestOutput(
        net_count=len(listed),
        segment_count=sum(n.segment_count or 0 for n in listed),
        estimated_length=round(sum(n.estimated_length or 0 for n in listed), 3),
        nets=listed,
        copper_considered=args.consider_copper,
        **read.fields(),
    )


def _end(end: End) -> PadEnd:
    pad = end.item.pad
    kind = "graphic" if end.item.kind == "footprint graphic" else end.item.kind
    if pad is None:
        return PadEnd(reference=None, pad=None, item=kind)  # type: ignore[arg-type]
    return PadEnd(reference=pad.reference, pad=pad.number, item="pad")


def _segment(a: End, b: End) -> Segment:
    (x1, y1), (x2, y2) = a.at, b.at
    dx, dy = x2 - x1, y2 - y1
    return Segment(
        start_pad=_end(a),
        to=_end(b),
        start=XYPoint(x=round(x1, 6), y=round(y1, 6)),
        end=XYPoint(x=round(x2, 6), y=round(y2, 6)),
        dx=round(dx, 3),
        dy=round(dy, 3),
        length=round(math.hypot(dx, dy), 3),
        angle=round(math.degrees(math.atan2(dy, dx)), 1),
    )
